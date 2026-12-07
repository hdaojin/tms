(() => {
  const preview = document.querySelector("[data-plan-title-preview]");
  if (!preview?.form) return;

  const fields = preview.form.elements;
  const update = () => {
    const cycle = fields.training_cycle.selectedOptions[0]?.dataset;
    const start = fields.start_date.value;
    const end = fields.end_date.value;
    if (!cycle?.cycleName || !start || !end || fields.start_date.valueAsNumber > fields.end_date.valueAsNumber) {
      preview.value = "选择训练周期并填好起止日期后生成。";
      return;
    }

    const [year, month, day] = start.split("-").map(Number);
    const [endYear, endMonth, endDay] = end.split("-").map(Number);
    let dates = `${year}年${month}月${day}日`;
    if (start !== end) {
      dates += `—${year === endYear ? "" : `${endYear}年`}${endMonth}月${endDay}日`;
    }
    const audience = fields.implementation_audience.value.trim() || preview.dataset.defaultAudience;
    preview.value = [audience, cycle.cycleName, cycle.skillProject, `${dates}训练计划`].filter(Boolean).join(" · ");
  };

  preview.form.addEventListener("input", update);
  preview.form.addEventListener("change", update);
  preview.form.addEventListener("reset", () => setTimeout(update, 0));
  update();
})();
