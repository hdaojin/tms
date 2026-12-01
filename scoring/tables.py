from core.tables import BaseTable, DetailLinkColumn

from .models import ScoringAspect, ScoringScheme


class ScoringSchemeTable(BaseTable):
    module_name = DetailLinkColumn("scoring:scheme_detail", verbose_name="模块名称")

    class Meta(BaseTable.Meta):
        model = ScoringScheme
        fields = ("assessment_module", "module_code", "module_name", "total_mark", "parser_version")


class ScoringAspectTable(BaseTable):
    class Meta(BaseTable.Meta):
        model = ScoringAspect
        fields = ("code", "aspect_type", "description", "calculation_row", "max_mark", "source_row_number")
