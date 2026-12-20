(() => {
  const kind = document.querySelector("#id_kind");
  const mode = document.querySelector("#id_adjustment_mode");
  const panel = document.querySelector("[data-adjustment-mode]");
  const quantityLabel = document.querySelector("[data-quantity-label]");
  const quantityHelp = document.querySelector("[data-quantity-help]");
  if (!kind || !mode || !panel || !quantityLabel || !quantityHelp) return;

  const update = () => {
    const isAdjustment = kind.value === "adjust";
    const isCount = isAdjustment && mode.value === "count";
    panel.hidden = !isAdjustment;
    quantityLabel.textContent = isCount ? "Counted on-hand quantity" : "Quantity";
    quantityHelp.textContent = isCount
      ? "Enter the physical on-hand total. Reserved stock cannot be reduced below open reservations."
      : "Use a positive quantity. For an adjustment, prefix a reduction with a minus sign.";
  };
  kind.addEventListener("change", update);
  mode.addEventListener("change", update);
  update();
})();
