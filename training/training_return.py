from datetime import date
from urllib.parse import urlencode, urlsplit, urlunsplit

from django.http import QueryDict
from django.urls import reverse

from core.utils.breadcrumbs import Breadcrumb

LOG_LIST_FILTERS = {"q", "plan", "date_from", "date_to", "member_role", "sort", "page"}
LOG_ORIGINS = {
    "list": ("训练日志", "training:log_list", "training.view_traininglog", LOG_LIST_FILTERS),
    "stats": (
        "训练日志提交统计", "training:monthly_stats", "training.view_traininglog_statistics",
        {"q", "plan", "date_from", "date_to", "status"},
    ),
}


def return_params(params):
    try:
        day = date.fromisoformat(params.get("return_date", ""))
    except ValueError:
        return {}
    query = {"date": day.isoformat()}
    if (scope := params.get("return_scope")) in ("week", "all"):
        query["scope"] = scope
    if params.get("return_history") == "1":
        query["history"] = "1"
    if params.get("return_plan", "").isascii() and params.get("return_plan", "").isdigit():
        query["plan"] = params["return_plan"]
    return query


def training_return(request):
    query = return_params(request.GET)
    if query and request.user.has_perm("training.view_trainingtask"):
        return Breadcrumb("我的训练", f"{reverse('training:my_training')}?{urlencode(query)}")
    return None


def with_training_return(url, query):
    if not query:
        return url
    suffix = urlencode({f"return_{key}": value for key, value in query.items()})
    parts = urlsplit(url)
    return urlunsplit(parts._replace(query=f"{parts.query}&{suffix}" if parts.query else suffix))


def log_filter_query(source, query):
    allowed = LOG_ORIGINS[source][3]
    return urlencode({key: value for key, value in QueryDict(query).items() if key in allowed and value})


def log_return(request):
    source = request.GET.get("log_from")
    if source not in LOG_ORIGINS:
        return None
    label, route, permission, _ = LOG_ORIGINS[source]
    if not request.user.has_perm(permission):
        return None
    query = log_filter_query(source, request.GET.get("log_filters", ""))
    path = reverse(route)
    return Breadcrumb(label, f"{path}?{query}" if query else path)


def with_log_source(url, source, query):
    query = log_filter_query(source, query)
    if not query:
        return url
    params = urlencode({"log_from": source, "log_filters": query})
    parts = urlsplit(url)
    return urlunsplit(parts._replace(query=f"{parts.query}&{params}" if parts.query else params))


def with_log_return(url, request):
    url = with_training_return(url, return_params(request.GET))
    if log_return(request):
        return with_log_source(url, request.GET["log_from"], request.GET.get("log_filters", ""))
    return url
