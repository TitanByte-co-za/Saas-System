(() => {
  const selects = [...document.querySelectorAll("select[data-unit-map]")];
  const unitFor = (select, id) => {
    try { return JSON.parse(select.dataset.unitMap || "{}")[id] || ""; } catch (_) { return ""; }
  };
  const update = (select) => {
    const suffix = select.name.replace(/^product/, "");
    const snapshot = document.querySelector(`[name="expected_unit${suffix}"]`);
    if (snapshot) snapshot.value = unitFor(select, select.value);
  };
  selects.forEach((select) => select.addEventListener("change", () => update(select)));
  const scan = document.querySelector("[data-code-map]");
  if (scan) scan.addEventListener("input", () => {
    let codes = {};
    try { codes = JSON.parse(scan.dataset.codeMap || "{}"); } catch (_) {}
    const key = scan.value.replace(/\s/g, "").toUpperCase();
    const match = codes[key];
    if (!match) return;
    const select = selects.find((item) => item.name === "product");
    if (!select) return;
    select.value = String(match[0]);
    select.dispatchEvent(new Event("change", { bubbles: true }));
  });
})();
