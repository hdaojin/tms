from core.tables import ActionsColumn, BaseDateColumn, BaseTable, DetailLinkColumn
from .models import Assessment, AssessmentModule, AssessmentParticipant, CompetitionPerson, CompetitionRole


class AssessmentTable(BaseTable):
    name = DetailLinkColumn("assessments:assessment_detail", verbose_name="名称")
    start_date = BaseDateColumn()
    end_date = BaseDateColumn()
    actions = ActionsColumn(
        edit_url="assessments:assessment_edit", edit_perm="assessments.change_assessment", edit_allowed_attr="can_edit"
    )

    class Meta(BaseTable.Meta):
        model = Assessment
        fields = ["code", "name", "assessment_type", "start_date", "end_date", "status", "actions"]


class AssessmentModuleTable(BaseTable):
    name = DetailLinkColumn("assessments:module_detail", verbose_name="模块名称")
    actions = ActionsColumn(
        edit_url="assessments:module_edit", edit_perm="assessments.change_assessmentmodule", edit_allowed_attr="can_edit"
    )

    class Meta(BaseTable.Meta):
        model = AssessmentModule
        fields = ["assessment", "code", "name", "total_mark", "duration_minutes", "actions"]


class AssessmentParticipantTable(BaseTable):
    display_name = DetailLinkColumn(
        "assessments:participant_detail", verbose_name="显示名称", allowed_attr="can_view_participant_detail",
    )

    class Meta(BaseTable.Meta):
        model = AssessmentParticipant
        fields = ["assessment", "display_name", "role", "organization"]


class CompetitionPersonTable(BaseTable):
    actions = ActionsColumn(
        edit_url="assessments:competition_person_edit",
        edit_perm="assessments.change_competitionperson",
    )

    class Meta(BaseTable.Meta):
        model = CompetitionPerson
        fields = ["name", "organization", "country_or_region", "title", "email", "is_active", "actions"]


class CompetitionRoleTable(BaseTable):
    actions = ActionsColumn(
        edit_url="assessments:competition_role_edit",
        edit_perm="assessments.change_competitionrole",
    )

    class Meta(BaseTable.Meta):
        model = CompetitionRole
        fields = ["code", "name", "english_name", "category", "order", "is_active", "actions"]
