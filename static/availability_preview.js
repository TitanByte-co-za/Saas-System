(() => {
  const panel = document.querySelector("[data-stock-availability]");
  if (!panel) return;
  const product = document.querySelector("#id_product");
  const location = document.querySelector("#id_source_location");
  const scan = document.querySelector("#id_scan_code");
  const output = panel.querySelector("[data-stock-availability-values]");
  if (!product || !location || !output) return;

  let requestNumber = 0;
  let controller = null;
  let timer = null;

  const refresh = async () => {
    const current = ++requestNumber;
    if (controller) controller.abort();
    controller = null;
    if (!location.value || (!product.value && !scan?.value.trim())) {
      panel.hidden = true;
      return;
    }
    panel.hidden = false;
    output.textContent = "Loading current stock…";
    const params = new URLSearchParams({ location: location.value });
    if (scan?.value.trim()) params.set("scan_code", scan.value.trim());
    else params.set("product", product.value);
    controller = new AbortController();
    try {
      const response = await fetch(`${panel.dataset.endpoint}?${params.toString()}`, {
        credentials: "same-origin",
        headers: { Accept: "application/json" },
        signal: controller.signal,
      });
      const data = await response.json();
      if (current !== requestNumber) return;
      if (!response.ok) throw new Error(data.error || "Stock could not be loaded.");
      output.textContent = `${data.product}: ${data.on_hand} ${data.unit} on hand, ${data.reserved} reserved, ${data.available} available.`;
    } catch (error) {
      if (error.name === "AbortError" || current !== requestNumber) return;
      output.textContent = "Current stock estimate unavailable. The transaction will still be checked when recorded.";
    }
  };

  if (scan?.value.trim() && product.value) product.value = "";
  const schedule = () => {
    window.clearTimeout(timer);
    timer = window.setTimeout(refresh, 200);
  };
  product.addEventListener("change", () => {
    if (product.value && scan?.value) scan.value = "";
    schedule();
  });
  location.addEventListener("change", schedule);
  scan?.addEventListener("input", () => {
    if (scan.value.trim()) product.value = "";
    schedule();
  });
  refresh();
})();
