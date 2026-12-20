(() => {
  const input = document.querySelector("[data-camera-scan]");
  const button = document.querySelector("[data-camera-button]");
  const video = document.querySelector("[data-camera-video]");
  const status = document.querySelector("[data-camera-status]");
  if (!input || !button || !video || !status) return;

  let stream = null;
  let running = false;
  const stop = () => {
    running = false;
    if (stream) stream.getTracks().forEach((track) => track.stop());
    stream = null;
    video.srcObject = null;
    video.hidden = true;
    button.textContent = "Use camera to scan";
  };

  button.addEventListener("click", async () => {
    if (running) {
      stop();
      status.textContent = "Camera stopped.";
      return;
    }
    if (!window.BarcodeDetector || !navigator.mediaDevices?.getUserMedia) {
      status.textContent = "Camera scanning is not supported here. Type the code or use a keyboard barcode scanner.";
      return;
    }
    try {
      const supported = await BarcodeDetector.getSupportedFormats();
      const formats = ["qr_code", "code_128", "code_39", "ean_13", "ean_8", "upc_a", "upc_e"]
        .filter((format) => supported.includes(format));
      if (!formats.length) throw new Error("No supported barcode formats are available.");
      const detector = new BarcodeDetector({ formats });
      stream = await navigator.mediaDevices.getUserMedia({ audio: false, video: { facingMode: { ideal: "environment" } } });
      video.srcObject = stream;
      video.hidden = false;
      await video.play();
      running = true;
      button.textContent = "Stop camera";
      status.textContent = "Point the camera at a stock label. The camera is used only in this browser.";
      const scan = async () => {
        if (!running) return;
        try {
          const results = await detector.detect(video);
          const code = results.find((result) => result.rawValue)?.rawValue;
          if (code) {
            input.value = code;
            input.dispatchEvent(new Event("input", { bubbles: true }));
            stop();
            if (input.dataset.cameraScan === "lookup") {
              status.textContent = "Code found. Looking up the product in this stocktake.";
              const form = input.closest("form");
              form.requestSubmit();
            } else {
              status.textContent = "Code filled. Review it, then enter the quantity and transaction details.";
              document.querySelector("[name=quantity]")?.focus();
            }
            return;
          }
        } catch (_error) {
          stop();
          status.textContent = "Could not read a code. Try again or use a keyboard barcode scanner.";
          return;
        }
        window.requestAnimationFrame(scan);
      };
      window.requestAnimationFrame(scan);
    } catch (_error) {
      stop();
      status.textContent = "Camera access is unavailable. Allow camera access on this secure site, or use a keyboard scanner.";
    }
  });
  window.addEventListener("pagehide", stop, { once: true });
})();
