import os
import logging
import urllib.parse
import functools

import sanic
import aiohttp
import orjson
import babel.numbers
import babel.dates
import babel.lists
import redis.asyncio
from npf_renderer import VERSION as NPF_RENDERER_VERSION

from . import routes, priviblur_extractor, preferences, i18n
from .exceptions import error_handlers
from .config import load_config
from .helpers import setup_logging, helpers, render, ext_npf_renderer
from .version import VERSION, CURRENT_COMMIT, ASSET_VERSION


# Load configuration file

config = load_config(os.environ.get("PRIVIBLUR_CONFIG_LOCATION", "./config.toml"))

LOG_CONFIG = setup_logging.setup_logging(config.logging)
app = sanic.Sanic(
    "Priviblur",
    loads=orjson.loads,
    dumps=orjson.dumps,
    env_prefix="PRIVIBLUR_",
    log_config=LOG_CONFIG,
)
app.config.OAS = False

app.ctx.LANGUAGES = i18n.initialize_locales()
app.ctx.SUPPORTED_LANGUAGES = i18n.SUPPORTED_LANGUAGES

# Constants

app.config.TEMPLATING_PATH_TO_TEMPLATES = "src/templates"

app.ctx.LOGGER = logging.getLogger("priviblur")

app.ctx.CURRENT_COMMIT = CURRENT_COMMIT
app.ctx.ASSET_VERSION = ASSET_VERSION  # Used for cache busting
app.ctx.NPF_RENDERER_VERSION = NPF_RENDERER_VERSION
app.ctx.VERSION = VERSION

app.ctx.URL_HANDLER = helpers.url_handler
app.ctx.BLACKLIST_RESPONSE_HEADERS = ("access-control-allow-origin", "alt-svc", "server")

app.ctx.PRIVIBLUR_CONFIG = config
app.ctx.translate = i18n.translate

app.ctx.PRIVIBLUR_PARENT_DIR_PATH = os.path.abspath(os.path.dirname(os.path.dirname(__file__)))
app.ctx.create_user_friendly_error_message = error_handlers.create_user_friendly_error_message


@app.listener("before_server_start")
async def initialize(app):
    priviblur_backend = app.ctx.PRIVIBLUR_CONFIG.backend

    main_timeout = aiohttp.ClientTimeout(
        total=priviblur_backend.main_response_timeout,
    sock_connect=priviblur_backend.main_connect_timeout,
    sock_read=priviblur_backend.main_read_timeout,
    )

    image_timeout = aiohttp.ClientTimeout(
        total=priviblur_backend.image_response_timeout,
        sock_connect=priviblur_backend.image_connect_timeout,
        sock_read=priviblur_backend.image_read_timeout,
    )

    # Shared by the API, media and at.tumblr.com clients
    user_agent = priviblur_backend.user_agent or priviblur_extractor.TumblrAPI.USER_AGENT

    app.ctx.TumblrAPI = await priviblur_extractor.TumblrAPI.create(
        main_request_timeout=main_timeout,
        json_loads=orjson.loads,
        authorization_token=priviblur_backend.authorization_token,
        user_agent=user_agent,
    )

    media_request_headers = {
        # See TumblrAPI.USER_AGENT: mandatory, not cosmetic (issue #2)
        "user-agent": user_agent,
        "accept-encoding": "gzip, deflate",
        "accept": "image/avif,image/webp,image/png,image/svg+xml,image/*;q=0.8,*/*;q=0.5",
        "accept-language": "en-US,en;q=0.5",
        "connection": "keep-alive",
        "te": "trailers",
        "referer": "https://www.tumblr.com/",
    }


    # TODO set pool size for image requests

    
    def create_image_client(url, timeout=image_timeout):
        return aiohttp.ClientSession(url, headers=media_request_headers, timeout=timeout)

    app.ctx.Media64Client = create_image_client("https://64.media.tumblr.com")

    app.ctx.Media49Client = create_image_client("https://49.media.tumblr.com")

    app.ctx.Media44Client = create_image_client("https://44.media.tumblr.com")

    app.ctx.MediaVeClient = create_image_client("https://ve.media.tumblr.com")

    app.ctx.MediaVaClient = create_image_client("https://va.media.tumblr.com")

    app.ctx.MediaGenericClient = aiohttp.ClientSession(
        headers=media_request_headers,
        timeout=image_timeout,
    )

    app.ctx.AudioClient = create_image_client("https://a.tumblr.com")

    app.ctx.TumblrAssetClient = create_image_client("https://assets.tumblr.com")

    app.ctx.TumblrStaticClient = create_image_client("https://static.tumblr.com")

    app.ctx.TumblrAtClient = aiohttp.ClientSession(
        "https://at.tumblr.com",
        headers={"user-agent": user_agent},
        timeout=main_timeout,
    )

    # Initialize database
    if cache_url := app.ctx.PRIVIBLUR_CONFIG.cache.url:
        cache_config = app.ctx.PRIVIBLUR_CONFIG.cache

        try:
            # Short timeouts on purpose. The cache lives next door, so anything
            # slower than a second is not worth waiting for, and while it is
            # down every single request pays this wait before falling back to
            # the uncached path. Measured with the cache stopped: the default
            # timeout turned 1.9s responses into 6.4s ones. See issue #21.
            app.ctx.CacheDb = redis.asyncio.from_url(
                cache_url,
                protocol=3,
                decode_responses=True,
                socket_connect_timeout=cache_config.connect_timeout,
                socket_timeout=cache_config.socket_timeout,
            )
            await app.ctx.CacheDb.ping()
        except redis.exceptions.RedisError as e:
            # RedisError is the parent class, not just ConnectionError. A wrong
            # password raises AuthenticationError, a server still loading a
            # dump raises BusyLoadingError, an unsupported protocol raises
            # ResponseError: none of those were caught, so a cache problem
            # stopped the whole application from starting. A cache is optional
            # by definition. See issue #24.
            app.ctx.LOGGER.error(
                "Error: unable to reach the cache (%s: %s). "
                "Disabling it until the problem can be fixed. "
                "Check the cache server and the url in your configuration file.",
                type(e).__name__,
                e,
            )
            app.ctx.CacheDb = None
    else:
        app.ctx.CacheDb = None

    app.ctx.render = render.render_template

    # Add additional jinja filters and functions

    app.ext.environment.add_extension("jinja2.ext.do")

    app.ext.environment.filters["encodepathsegment"] = functools.partial(
        urllib.parse.quote, safe=""
    )

    app.ext.environment.filters["update_query_params"] = helpers.update_query_params
    app.ext.environment.filters["remove_query_params"] = helpers.remove_query_params
    app.ext.environment.filters["deseq_urlencode"] = helpers.deseq_urlencode
    app.ext.environment.filters["ensure_single_prefix_slash"] = (
        helpers.prefix_slash_in_url_if_missing
    )

    app.ext.environment.filters["format_decimal"] = babel.numbers.format_decimal
    app.ext.environment.filters["format_date"] = babel.dates.format_date
    app.ext.environment.filters["format_datetime"] = babel.dates.format_datetime

    app.ext.environment.filters["format_list"] = babel.lists.format_list

    app.ext.environment.globals["translate"] = i18n.translate
    app.ext.environment.globals["url_handler"] = helpers.url_handler
    app.ext.environment.globals["format_npf"] = ext_npf_renderer.format_npf
    app.ext.environment.globals["create_poll_callback"] = helpers.create_poll_callback
    app.ext.environment.globals["create_reblog_attribution"] = (
        helpers.create_reblog_attribution_link
    )

    app.ext.environment.tests["a_post"] = lambda element: isinstance(
        element, priviblur_extractor.models.post.Post
    )


@app.listener("main_process_start")
async def main_startup_listener(app):
    """Startup listener to notify of priviblur startup"""
    print(f"Starting up Priviblur version {VERSION}")


@app.get("/")
async def root(request):
    return sanic.redirect(request.app.url_for("explore._trending"))


@app.route("/robots.txt")
async def robotstxt_route(request):
    return await sanic.file("./assets/robots.txt")


@app.route("/favicon.ico")
async def favicon_route(request):
    """Serves the icon browsers request without being told to.

    Without this route the request falls through to the generic 404 handler,
    which renders the full error template: nearly 3 KB of HTML, with its Jinja,
    its translations and its stylesheets, to answer a request for an icon. That
    happened on every visit of every user. See issue #20.
    """
    # max_age is sanic.file()'s own parameter, not a header we set ourselves.
    # Passing the header by hand does not work: sanic.file() adds its own
    # "cache-control: no-cache" when max_age is missing, and its setdefault is
    # case-sensitive, so a "Cache-Control" already in headers does not stop it.
    # The response ends up with both, and browsers honour the stricter one.
    return await sanic.file(
        "./assets/images/priviblur.png",
        mime_type="image/png",
        max_age=604800,
    )


@app.middleware("request", priority=1)
async def before_all_routes(request):
    request.ctx.preferences = preferences.UserPreferences(
        **config.default_user_preferences._asdict()
    )

    request.ctx.language = request.ctx.preferences.language

    request.ctx.preferences = request.ctx.preferences.replace_from_cookie(request)


@app.middleware("response")
async def after_all_routes(request, response):
    # https://github.com/iv-org/invidious/blob/master/src/invidious/routes/before_all.cr
    response.headers["x-xss-protection"] = "1; mode=block"
    response.headers["x-content-type-options"] = "nosniff"
    response.headers["referrer-policy"] = "same-origin"

    # The renderer emitting an iframe is not enough: this CSP has to allow it
    # too, or the browser blocks the frame and the option does nothing. Only
    # widened when the instance opted in. See issue #23.
    if app.ctx.PRIVIBLUR_CONFIG.backend.allow_external_embeds:
        child_src = "child-src 'self' blob: https:"
    else:
        child_src = "child-src 'self' blob:"

    # Only routes declared with ctx_embeddable=True (the post embed view) may
    # be framed by other sites. Everything else is limited to this instance,
    # which closes clickjacking on pages like /settings: nothing in Priviblur
    # frames itself, so 'self' costs nothing. See issue #27.
    if request.route and getattr(request.route.ctx, "embeddable", False):
        frame_ancestors = "frame-ancestors *"
    else:
        frame_ancestors = "frame-ancestors 'self'"

    response.headers["content-security-policy"] = "; ".join(
        [
            "default-src 'none'",
            "script-src 'self'",
            "style-src 'self' 'unsafe-inline'",
            "img-src 'self' data:",
            "font-src 'self' data:",
            "connect-src 'self'",
            "manifest-src 'self'",
            "media-src 'self'",
            child_src,
            frame_ancestors,
        ]
    )


# Register all routes:
for route in routes.BLUEPRINTS:
    app.blueprint(route)

# Register error handlers into Priviblur
error_handlers.register(app)

if __name__ == "__main__":
    app.run(
        host=config.deployment.host,
        port=config.deployment.port,
        workers=config.deployment.workers,
        dev=config.misc.dev_mode,
    )
