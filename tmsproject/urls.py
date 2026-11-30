"""
URL configuration for tmsproject project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/5.1/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""

from django.contrib import admin
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static
from django.contrib.auth.decorators import login_not_required  # type: ignore
from django.views.generic import TemplateView
# from django.contrib.flatpages import views as flatpage_views

from accounts.views import account_home
from core.home.views import HomeView
from notes.views import note_asset_view

admin.site.site_header = "TMS 管理后台"
admin.site.site_title = "TMS 管理后台"
admin.site.index_title = "欢迎来到 TMS 管理后台"

urlpatterns = [
    path(
        "robots.txt",
        login_not_required(
            TemplateView.as_view(
                template_name="robots.txt",
                content_type="text/plain",
            )
        ),
        name="robots_txt",
    ),
    path("admin/", admin.site.urls),
    # path("pages/", include("django.contrib.flatpages.urls")),  # 内置的 flatpages 应用
    path("accounts/", include("accounts.urls", namespace="accounts")),
    path("samba/", include("samba.urls", namespace="samba")),
    path("ai-models/", include("ai.urls", namespace="ai")),
    path("meetings/", include("meetings.urls", namespace="meetings")),
    path("notices/", include("notices.urls", namespace="notices")),
    path("notes/", include("notes.urls", namespace="notes")),
    path("behaviors/", include("behaviors.urls", namespace="behaviors")),
    path("countdown/", include("event_countdown.urls", namespace="event_countdown")),
    path("standards/", include("standards.urls", namespace="standards")),
    path("assessments/", include("assessments.urls", namespace="assessments")),
    path("training/", include("training.urls", namespace="training")),
    path("scoring/", include("scoring.urls", namespace="scoring")),
    path("evidence/", include("evidence.urls", namespace="evidence")),
    path("glossary/", include("glossary.urls", namespace="glossary")),
    path("worldskills-forum/", include("worldskills_forum.urls", namespace="worldskills_forum")),
    path("feedback/", include("feedback.urls", namespace="feedback")),
    path("notes-files/<str:repo>/<path:asset_path>", note_asset_view, name="note_asset"),
    path("home/", account_home, name="dashboard"),
    path("", login_not_required(HomeView.as_view()), name="home"),
]

# ===== 开发模式：组件演示应用 =====
if settings.DEBUG:
    urlpatterns.append(path("demo/", include("demo.urls", namespace="demo")))

# 在开发环境中添加静态文件和媒体文件的URL配置
if settings.DEBUG:
    urlpatterns += static(
        settings.STATIC_URL, document_root=getattr(settings, 'STATICFILES_DIRS', [settings.BASE_DIR / 'static'])[0]
    )
    urlpatterns += static(settings.MEDIA_URL, document_root=getattr(settings, 'MEDIA_ROOT', None))

# # Flatpages 全局兜底（不要 pages 前缀）：必须放在最后，避免吞掉其它路由与静态路由
# urlpatterns += [
#     path("<path:url>", login_not_required(flatpage_views.flatpage), name="flatpage"),
# ]
