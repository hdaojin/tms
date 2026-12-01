from core.tables import ActionsColumn, BaseTable, DetailLinkColumn
from .models import KnowledgeEvidence


class KnowledgeEvidenceTable(BaseTable):
    title = DetailLinkColumn("evidence:evidence_detail", verbose_name="标题")
    actions = ActionsColumn(
        edit_url="evidence:evidence_edit", edit_perm="evidence.change_knowledgeevidence", edit_allowed_attr="can_edit"
    )

    class Meta(BaseTable.Meta):
        model = KnowledgeEvidence
        fields = ["title", "skill_project", "assessment_module", "source_type", "review_status", "actions"]
