from core.tables import ActionsColumn, BaseDateTimeColumn, BaseTable, DetailLinkColumn
from accounts.services.users import get_user_display_name

from .models import GlossaryEntry, GlossaryEntryProposal, GlossaryImport, ProfessionalGlossary, StudySession


class GlossaryBrowseTable(BaseTable):
    class Meta(BaseTable.Meta):
        model = GlossaryEntry
        fields = ("glossary", "english_term", "acronym", "chinese_translation")


class ProfessionalGlossaryTable(BaseTable):
    name = DetailLinkColumn("glossary:manage_entry_list", verbose_name="词库名称", view_perm="glossary.view_glossaryentry")
    updated_at = BaseDateTimeColumn(format="SHORT_DATETIME_FORMAT")
    actions = ActionsColumn(edit_url="glossary:glossary_edit", edit_perm="glossary.change_professionalglossary")

    class Meta(BaseTable.Meta):
        model = ProfessionalGlossary
        fields = ("skill_project", "name", "is_active", "updated_at", "actions")


class GlossaryEntryTable(BaseTable):
    updated_at = BaseDateTimeColumn(format="SHORT_DATETIME_FORMAT")
    actions = ActionsColumn(edit_url="glossary:entry_edit", edit_perm="glossary.change_glossaryentry")

    class Meta(BaseTable.Meta):
        model = GlossaryEntry
        fields = ("english_term", "acronym", "chinese_translation", "source", "is_active", "updated_at", "actions")


class ProposalTable(BaseTable):
    english_term = DetailLinkColumn("glossary:proposal_detail", verbose_name="英文")
    created_at = BaseDateTimeColumn()

    def render_submitted_by(self, value):
        return get_user_display_name(value)

    class Meta(BaseTable.Meta):
        model = GlossaryEntryProposal
        fields = ("english_term", "glossary", "submitted_by", "status", "created_at")


class GlossaryImportTable(BaseTable):
    original_filename = DetailLinkColumn("glossary:import_detail", verbose_name="原始文件名")
    created_at = BaseDateTimeColumn()

    def render_imported_by(self, value):
        return get_user_display_name(value)

    class Meta(BaseTable.Meta):
        model = GlossaryImport
        fields = ("original_filename", "glossary", "imported_by", "status", "created_at")


class StudySessionTable(BaseTable):
    started_at = BaseDateTimeColumn()
    # 会话没有标题，用户与词库也各自独立，保留会话统计入口。
    actions = ActionsColumn(view_url="glossary:session_summary", view_label="统计")

    def render_user(self, value):
        return get_user_display_name(value)

    class Meta(BaseTable.Meta):
        model = StudySession
        fields = ("user", "glossary", "mode", "target_count", "status", "started_at", "actions")
