from pathlib import Path

from bs4 import BeautifulSoup
from django import forms
from django.conf import settings
from django.template import Context, Engine
from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase

from core.utils.listing import FilterableListMixin, ListFilterSpec


class ListPageTemplateTests(SimpleTestCase):
    def setUp(self):
        # 隔离外层导航，仅验证真实公共列表模板的继承和区域边界。
        templates = {
            "layouts/app.html": "{% block content %}{% endblock %}",
            "common/table_page.html": (Path(settings.BASE_DIR) / "templates/common/table_page.html").read_text(
                encoding="utf-8"
            ),
            "components/list_filter_tabs.html": "",
            "components/table_wrapper.html": '<section data-test-table>结果</section>',
            "components/list_filter_toolbar.html": '<form method="get" data-test-filters>筛选</form>',
            "legacy.html": '{% extends "common/table_page.html" %}{% block content %}<a>新增</a>{{ block.super }}{% endblock %}',
            "slots.html": (
                '{% extends "common/table_page.html" %}'
                '{% block list_filters %}<div>专用筛选</div>{% endblock %}'
                '{% block list_bulk_actions %}<div>批量操作</div>{% endblock %}'
                '{% block list_table %}<div>自定义矩阵</div>{% endblock %}'
            ),
        }
        self.engine = Engine(loaders=[("django.template.loaders.locmem.Loader", templates)])

    def test_default_page_has_no_empty_filters_bulk_form_or_selection(self):
        html = self.engine.get_template("common/table_page.html").render(Context())
        soup = BeautifulSoup(html, "html.parser")
        self.assertIsNotNone(soup.select_one("#list-results [data-test-table]"))
        self.assertIsNone(soup.find("form"))
        self.assertIsNone(soup.find("input"))

    def test_filters_are_outside_result_container_and_legacy_content_is_preserved(self):
        html = self.engine.get_template("legacy.html").render(Context({"list_filter_controls": ["q"]}))
        soup = BeautifulSoup(html, "html.parser")
        results = soup.select_one("#list-results")
        self.assertEqual(soup.find("a").get_text(), "新增")
        self.assertIsNotNone(soup.select_one("[data-test-filters]"))
        self.assertIsNone(results.find("form"))
        self.assertLess(html.index("新增"), html.index("筛选"))
        self.assertLess(html.index("筛选"), html.index("结果"))

    def test_independent_blocks_keep_three_area_order_and_support_custom_results(self):
        html = self.engine.get_template("slots.html").render(Context({"list_filter_target_id": "records-results"}))
        soup = BeautifulSoup(html, "html.parser")
        self.assertIsNotNone(soup.select_one("#records-results"))
        self.assertLess(html.index("专用筛选"), html.index("批量操作"))
        self.assertLess(html.index("批量操作"), html.index("自定义矩阵"))
        self.assertIsNone(soup.select_one("[data-test-table]"))


class FilterToolbarTests(SimpleTestCase):
    def test_auto_filter_form_has_no_script_fallback_and_preserves_sort(self):
        request = RequestFactory().get("/users/", {"sort": "-name", "page": "3"})
        html = render_to_string("components/list_filter_toolbar.html", {
            "list_filter_url": "/users/", "list_filter_target_id": "list-results",
            "list_filter_advanced_controls": [{"type": "date", "name": "date", "label": "日期"}],
            "request": request,
        })
        soup = BeautifulSoup(html, "html.parser")
        form = soup.select_one("form[data-list-filter]")
        self.assertEqual(form["hx-trigger"], "submit")
        self.assertEqual(form.select_one('input[name="sort"]')["value"], "-name")
        self.assertIsNone(form.select_one('input[name="page"]'))
        self.assertIsNotNone(form.select_one('noscript button[type="submit"]'))
        self.assertIsNone(form.select_one('button[type="submit"]:not(noscript button)'))

    def test_full_page_filter_keeps_no_script_submit(self):
        html = render_to_string("components/list_filter_toolbar.html", {
            "list_filter_url": "/records/", "list_filter_htmx_disabled": True,
        })
        soup = BeautifulSoup(html, "html.parser")
        self.assertFalse(soup.form.has_attr("hx-get"))
        self.assertIsNotNone(soup.select_one('noscript button[type="submit"]'))

    def test_existing_layout_is_default_and_compact_layout_is_opt_in(self):
        controls = [
            {"type": "search", "name": "q", "label": "搜索", "value": "", "placeholder": "姓名"},
            {"type": "select", "name": "role", "label": "角色", "value": "", "empty_label": "全部角色", "choices": []},
        ]
        context = {"list_filter_controls": controls, "list_filter_url": "/users/", "list_filter_target_id": "list-results"}
        default = BeautifulSoup(render_to_string("components/list_filter_toolbar.html", context), "html.parser")
        self.assertIn("md:w-96", default.select_one('input[name="q"]').parent["class"])
        self.assertIn("md:w-36", default.select_one('select[name="role"]').parent["class"])
        compact = BeautifulSoup(render_to_string("components/list_filter_toolbar.html", {
            **context, "list_filter_compact": True,
        }), "html.parser")
        self.assertIn("md:w-72", compact.select_one('input[name="q"]').parent["class"])
        self.assertIn("w-fit", compact.select_one('select[name="role"]').parent["class"])


class ListFilterMixinTests(SimpleTestCase):
    def test_search_first_and_more_than_one_search_rejected(self):
        view = FilterableListMixin()
        dropdown = ListFilterSpec("role", "角色", "select")
        search = ListFilterSpec("q", "搜索", "search")
        view.list_filter_specs = (dropdown, search)
        self.assertEqual(view.resolved_list_filter_specs, (search, dropdown))

        duplicate = FilterableListMixin()
        duplicate.list_filter_specs = (search, ListFilterSpec("name", "名称", "search"))
        with self.assertRaisesMessage(ValueError, "最多支持一个搜索控件"):
            duplicate.resolved_list_filter_specs

    def test_links_preserve_only_declared_filters_and_clear_pagination(self):
        view = FilterableListMixin()
        view.list_filter_specs = (
            ListFilterSpec("q", "搜索", "search"),
            ListFilterSpec("status", "状态", "select", choices=(("open", "待处理"),)),
            ListFilterSpec("year", "年份", "select", choices=(("2026", "2026"),), advanced=True),
        )
        view.list_filter_status_param = "status"
        view.request = RequestFactory().get("/records/", {
            "q": "target", "status": "open", "year": "2026", "page": "3", "unknown": "ignored",
        })
        self.assertEqual(view.get_list_filter_tabs()[0]["href"], "/records/?q=target&year=2026")
        self.assertEqual(view.get_list_filter_active_items()[-1]["href"], "/records/?q=target&status=open")


class BulkToolbarTests(SimpleTestCase):
    class ActionForm(forms.Form):
        operation = forms.ChoiceField(
            label="操作",
            choices=[("", "请选择操作"), ("export", "导出")],
            widget=forms.Select(attrs={"data-bulk-operation": ""}),
        )

    def render_toolbar(self, **kwargs):
        html = render_to_string(
            "components/list_bulk_actions.html",
            {
                "operation_field": self.ActionForm()["operation"],
                "matching_count": 25,
                **kwargs,
            },
        )
        return BeautifulSoup(html, "html.parser")

    def test_default_toolbar_is_generic_and_does_not_create_a_post_form(self):
        soup = self.render_toolbar()
        self.assertIsNone(soup.find("form"))
        self.assertIsNone(soup.select_one("[data-select-all]"))
        self.assertEqual(soup.select_one("[data-selection-mode]")["name"], "selection")
        self.assertEqual(soup.select_one("[data-selection-mode]")["value"], "selected")
        self.assertEqual(soup.select_one("[data-selection-status]").get_text(), "已选择 0 条记录")
        self.assertIsNotNone(soup.select_one("select[data-bulk-operation]"))

    def test_backend_explicitly_enables_all_matching_and_business_labels(self):
        soup = self.render_toolbar(allow_select_all=True, selection_label="位用户", selection_name="target_mode")
        self.assertTrue(soup.select_one("[data-select-all]").has_attr("hidden"))
        self.assertIn("25 位用户", soup.select_one("[data-select-all]").get_text())
        self.assertEqual(soup.select_one("[data-selection-mode]")["name"], "target_mode")

    def test_empty_results_disable_execution_and_omit_all_matching(self):
        soup = self.render_toolbar(matching_count=0, allow_select_all=True)
        self.assertTrue(soup.select_one('button[type="submit"]').has_attr("disabled"))
        self.assertIsNone(soup.select_one("[data-select-all]"))
