import datetime
from typing import Optional, Dict, Any

import sanic
import sanic_ext

ERROR_TEMPLATES = ("misc/msg_error", "misc/generic_error")


def render_plain_error(context: Dict[str, Any], status: int):
    """Renders the context of an error page as plain text, for feed readers"""
    if exception_name := context.get("exception_name"):
        lines = [exception_name, context.get("exception_message")]
    else:
        lines = [context.get("error_heading"), context.get("error_description")]

    return sanic.text("\n".join(line for line in lines if line) + "\n", status=status)


# Wrapper around sanic_ext.render
async def render_template(template: str = "", context: Optional[Dict[str, Any]] = None, **kwargs):
    jinja_context = context or {}
    # Append additional context

    request = sanic.Request.get_current()

    jinja_context.update(getattr(request.ctx, "breq_jinja_context", {}))

    # A request is RSS when either the route was declared with ctx_rss=True
    # (explore, search, tagged, blogs) or the handler set it at runtime
    # (routes/blogs/post.py). Both are legitimate, so this is an OR; the
    # request.route check only guards the first one. Parenthesised because
    # "a and b or c" reads ambiguously. See issue #22.
    if (request.route and hasattr(request.route.ctx, "rss")) or hasattr(request.ctx, "rss"):
        # The error pages have no RSS version, and some RSS routes force their
        # own template. Either way the error handler crashed in here and Sanic
        # answered a bare 500, hiding the real status. See issue #29.
        if template in ERROR_TEMPLATES:
            return render_plain_error(jinja_context, status=kwargs.get("status", 500))

        template = getattr(request.route.ctx, "template", None) or template
        template = f"rss/{template}.xml"
        kwargs["content_type"] = "application/rss+xml"

        if not (page_url := getattr(request.ctx, "page_url", None)):
            base_path = request.app.url_for(request.endpoint[:-4], **request.match_info)

            page_url = f"{request.app.ctx.PRIVIBLUR_CONFIG.deployment.base_url}{base_path}"
            if request.query_string:
                page_url += f"?{request.query_string}"

        jinja_context["page_url"] = page_url

        if (elements := jinja_context.get("blog")) and elements.posts:
            jinja_context["updated"] = elements.posts[-1].date
        elif (elements := jinja_context.get("timeline")) and elements.elements:
            jinja_context["updated"] = elements.elements[-1].date
        elif (elements := jinja_context.get("notes")) and elements.notes:
            jinja_context["updated"] = elements.notes[-1].date
        else:
            jinja_context["updated"] = datetime.datetime.now(tz=datetime.timezone.utc)

    template = f"{template}.jinja"

    return await sanic_ext.render(template, context=jinja_context, app=request.app, **kwargs)
