(function () {
  var storageKey = "stoneEstimator.apiKey";
  var keyInput = document.getElementById("api-key");
  var status = document.getElementById("quotes-status");
  if (!keyInput || !status) return;

  var detailRoot = document.querySelector("[data-quote-id]");
  var quoteId = detailRoot ? Number(detailRoot.getAttribute("data-quote-id")) : null;
  var approved = false;

  try {
    var saved = sessionStorage.getItem(storageKey);
    if (saved) keyInput.value = saved;
  } catch (err) {
    /* sessionStorage can be blocked. The key is simply not restored. */
  }

  function remember() {
    var value = keyInput.value.trim();
    try {
      if (value) sessionStorage.setItem(storageKey, value);
      else sessionStorage.removeItem(storageKey);
    } catch (err) {
      /* ignore */
    }
  }

  function say(message, isError) {
    status.textContent = message;
    status.className = isError ? "is-error" : "";
  }

  function keyOrWarn() {
    remember();
    var value = keyInput.value.trim();
    if (!value) {
      say("Enter the API key for this price book.", true);
      keyInput.focus();
      return "";
    }
    return value;
  }

  function formatMoney(cents) {
    var sign = cents < 0 ? "-" : "";
    var abs = Math.abs(cents);
    var dollars = Math.floor(abs / 100);
    var remainder = String(abs % 100).padStart(2, "0");
    return sign + "$" + dollars.toLocaleString("en-US") + "." + remainder;
  }

  function formatDate(value) {
    if (!value) return "";
    var date = new Date(value);
    if (isNaN(date.getTime())) return value;
    return date.toLocaleDateString("en-US", { year: "numeric", month: "short", day: "numeric" });
  }

  function customerName(record) {
    var quote = record.quote || {};
    var request = quote.request || {};
    var customer = request.customer || {};
    return customer.name || "Customer pending";
  }

  async function readDetail(response) {
    try {
      var body = await response.json();
      if (body && typeof body.detail === "string") return body.detail;
    } catch (err) {
      /* not JSON */
    }
    if (response.status === 503) {
      return "Quotes aren't available right now because the database isn't available.";
    }
    return "That request didn't go through.";
  }

  async function callApi(path, options) {
    var key = keyOrWarn();
    if (!key) return null;
    var headers = { "X-API-Key": key };
    var response;
    try {
      response = await fetch(path, {
        method: options.method || "GET",
        headers: headers,
      });
    } catch (err) {
      say("The network request failed. Try again.", true);
      return null;
    }
    if (!response.ok) {
      say(await readDetail(response), true);
      return null;
    }
    return response;
  }

  async function downloadPdf(id, isApproved) {
    var path = "/v1/quotes/" + id + "/pdf" + (isApproved ? "" : "?draft=true");
    var response = await callApi(path, { method: "GET" });
    if (!response) return;
    var blob = await response.blob();
    var url = URL.createObjectURL(blob);
    var link = document.createElement("a");
    link.href = url;
    link.download = "quote-" + id + ".pdf";
    document.body.appendChild(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
    say(isApproved ? "Downloaded the quote PDF." : "Downloaded a draft PDF. Finalize the quote for a clean copy.");
  }

  function renderList(records) {
    var list = document.getElementById("quote-list");
    var empty = document.getElementById("quote-list-empty");
    if (!list) return;
    list.innerHTML = "";
    if (!records.length) {
      if (empty) {
        empty.hidden = false;
        empty.textContent = "No saved quotes yet.";
      }
      return;
    }
    if (empty) empty.hidden = true;
    records
      .slice()
      .sort(function (a, b) {
        return (b.id || 0) - (a.id || 0);
      })
      .forEach(function (record) {
        var item = document.createElement("li");
        item.className = "quote-card";
        var title = document.createElement("p");
        title.className = "quote-card-title";
        title.textContent = customerName(record);
        var meta = document.createElement("p");
        meta.className = "meta";
        meta.textContent =
          (record.status || "draft") +
          " · " +
          formatMoney(record.total_cents || 0) +
          " · " +
          formatDate(record.created_at);
        var actions = document.createElement("div");
        actions.className = "action-row";
        var view = document.createElement("a");
        view.className = "button";
        view.href = "/quotes/" + record.id;
        view.textContent = "View details";
        var finalize = document.createElement("button");
        finalize.className = "button";
        finalize.type = "button";
        finalize.textContent = record.status === "approved" ? "Finalized" : "Approve";
        finalize.disabled = record.status === "approved";
        finalize.addEventListener("click", async function () {
          var response = await callApi("/v1/quotes/" + record.id + "/approve", { method: "POST" });
          if (!response) return;
          say("Quote " + (record.quote_number || record.id) + " is finalized.");
          loadQuotes();
        });
        var pdf = document.createElement("button");
        pdf.className = "button";
        pdf.type = "button";
        pdf.textContent = "Download PDF";
        pdf.addEventListener("click", function () {
          downloadPdf(record.id, record.status === "approved");
        });
        actions.appendChild(view);
        actions.appendChild(finalize);
        actions.appendChild(pdf);
        item.appendChild(title);
        item.appendChild(meta);
        item.appendChild(actions);
        list.appendChild(item);
      });
  }

  async function loadQuotes() {
    var response = await callApi("/v1/quotes", { method: "GET" });
    if (!response) return;
    var records = await response.json();
    renderList(Array.isArray(records) ? records : []);
    say(records.length ? records.length + " saved quote" + (records.length === 1 ? "" : "s") + "." : "");
  }

  function fillDetail(record) {
    var panel = document.getElementById("quote-detail");
    if (!panel) return;
    var quote = record.quote || {};
    var request = quote.request || {};
    approved = record.status === "approved";
    document.getElementById("detail-status").textContent = record.status || "";
    document.getElementById("detail-customer").textContent = customerName(record);
    document.getElementById("detail-project").textContent = request.project_name || "";
    document.getElementById("detail-address").textContent = request.project_address || "";
    document.getElementById("detail-material").textContent =
      quote.material_name || request.material_name || "";
    document.getElementById("detail-total").textContent = formatMoney(record.total_cents || 0);
    document.getElementById("detail-date").textContent = formatDate(record.created_at);
    var heading = document.getElementById("quote-heading");
    if (heading) heading.textContent = "Quote " + (record.quote_number || record.id);
    panel.hidden = false;
    var finalize = document.getElementById("finalize-quote");
    if (finalize) finalize.disabled = approved;
  }

  async function loadQuote() {
    if (!quoteId) return;
    var response = await callApi("/v1/quotes/" + quoteId, { method: "GET" });
    if (!response) return;
    fillDetail(await response.json());
    say("");
  }

  document.getElementById("forget-key").addEventListener("click", function () {
    keyInput.value = "";
    remember();
    say("The key was cleared from this tab.");
  });
  keyInput.addEventListener("change", remember);

  var loadQuotesButton = document.getElementById("load-quotes");
  if (loadQuotesButton) loadQuotesButton.addEventListener("click", loadQuotes);
  var loadQuoteButton = document.getElementById("load-quote");
  if (loadQuoteButton) loadQuoteButton.addEventListener("click", loadQuote);

  var finalize = document.getElementById("finalize-quote");
  if (finalize) {
    finalize.addEventListener("click", async function () {
      if (!quoteId) return;
      var response = await callApi("/v1/quotes/" + quoteId + "/approve", { method: "POST" });
      if (!response) return;
      fillDetail(await response.json());
      say("Finalized. You can download the PDF.");
    });
  }
  var pdf = document.getElementById("download-pdf");
  if (pdf) {
    pdf.addEventListener("click", function () {
      if (!quoteId) return;
      downloadPdf(quoteId, approved);
    });
  }

  if (keyInput.value.trim()) {
    if (quoteId) loadQuote();
    else if (loadQuotesButton) loadQuotes();
  }
})();
