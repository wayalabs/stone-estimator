(function () {
  document.documentElement.classList.add("js");

  function exactSqFt(lengthIn, depthIn) {
    return (lengthIn * depthIn) / 144;
  }

  function roundHalfUp(area) {
    var milli = Math.round(area * 1000);
    var whole = Math.floor(milli / 1000);
    var frac = milli - whole * 1000;
    if (frac >= 500) return whole + 1;
    return whole < 0 ? 0 : whole;
  }

  function exactText(lengthIn, depthIn) {
    var exact = (lengthIn * depthIn) / 144;
    var rounded = Math.round(exact * 1000) / 1000;
    return String(rounded);
  }

  function numberValue(input) {
    if (!input) return NaN;
    var value = String(input.value || "").trim();
    if (!value) return NaN;
    var amount = Number(value);
    return amount > 0 ? amount : NaN;
  }

  function fieldValue(id) {
    var node = document.getElementById(id);
    return node ? String(node.value || "").trim() : "";
  }

  function dollarsToCents(raw) {
    var text = String(raw || "")
      .replace(/[$,]/g, "")
      .trim();
    if (!text) return null;
    var amount = Number(text);
    if (!isFinite(amount) || amount < 0) return null;
    return Math.round(amount * 100);
  }

  function setupPieces() {
    var list = document.getElementById("piece-list");
    var add = document.getElementById("add-piece");
    var template = document.getElementById("piece-template");
    var note = document.getElementById("size-note");
    var splash = document.getElementById("backsplash_height_in");
    if (!list) return;

    function rows() {
      return list.querySelectorAll("[data-piece]");
    }

    function pieceFields(row) {
      return {
        label: row.querySelector("[name=piece_label]"),
        length: row.querySelector("[name=piece_length_in]"),
        depth: row.querySelector("[name=piece_depth_in]"),
      };
    }

    function pieceReady(row) {
      var fields = pieceFields(row);
      return isFinite(numberValue(fields.length)) && isFinite(numberValue(fields.depth));
    }

    function pieceBlank(row) {
      var fields = pieceFields(row);
      var label = fields.label ? String(fields.label.value || "").trim() : "";
      var length = fields.length ? String(fields.length.value || "").trim() : "";
      return !label && !length;
    }

    function pieceTitle(row, index) {
      var fields = pieceFields(row);
      var label = fields.label ? String(fields.label.value || "").trim() : "";
      return label || "Piece " + (index + 1);
    }

    function summaryText(row, index) {
      var fields = pieceFields(row);
      var lengthIn = numberValue(fields.length);
      var depthIn = numberValue(fields.depth);
      var area = roundHalfUp(exactSqFt(lengthIn, depthIn));
      return (
        pieceTitle(row, index) +
        " · " +
        lengthIn +
        " × " +
        depthIn +
        " in · " +
        area +
        " sq ft"
      );
    }

    function setCollapsed(row, collapsed) {
      row.classList.toggle("is-collapsed", collapsed);
      var summary = row.querySelector("[data-piece-summary]");
      if (summary && collapsed) {
        var index = Array.prototype.indexOf.call(rows(), row);
        summary.textContent = summaryText(row, index);
      }
    }

    function collapseCompleted(except) {
      rows().forEach(function (row) {
        if (row !== except && pieceReady(row)) setCollapsed(row, true);
      });
    }

    function expandOnly(row) {
      rows().forEach(function (other) {
        if (other === row) setCollapsed(other, false);
        else if (pieceReady(other)) setCollapsed(other, true);
      });
      var length = pieceFields(row).length;
      if (length) length.focus();
    }

    function enablePieceInputs() {
      rows().forEach(function (row) {
        row.querySelectorAll("input").forEach(function (input) {
          input.disabled = false;
        });
      });
    }

    function renderSize() {
      if (!note) return;
      var parts = [];
      var total = 0;
      var lengths = 0;
      var count = 0;
      rows().forEach(function (row, index) {
        var lengthIn = numberValue(row.querySelector("[name=piece_length_in]"));
        var depthIn = numberValue(row.querySelector("[name=piece_depth_in]"));
        if (!isFinite(lengthIn) || !isFinite(depthIn)) return;
        var exact = exactSqFt(lengthIn, depthIn);
        total += exact;
        lengths += lengthIn;
        count += 1;
        parts.push(
          "Piece " +
            (index + 1) +
            " " +
            lengthIn +
            " × " +
            depthIn +
            " in (" +
            exactText(lengthIn, depthIn) +
            " sq ft)"
        );
      });
      var height = numberValue(splash);
      if (isFinite(height) && lengths > 0) {
        var splashExact = exactSqFt(lengths, height);
        total += splashExact;
        parts.push(
          "Backsplash " +
            lengths +
            " × " +
            height +
            " in (" +
            exactText(lengths, height) +
            " sq ft)"
        );
      }
      if (!count) {
        note.textContent = "Enter length and depth in inches. Square feet are calculated for you.";
        return;
      }
      note.textContent = roundHalfUp(total) + " sq ft. " + parts.join("; ") + ".";
    }

    function bindRow(row) {
      if (!row || row.dataset.bound === "1") return;
      row.dataset.bound = "1";
      row.querySelectorAll("[data-remove-piece]").forEach(function (button) {
        button.addEventListener("click", function () {
          if (rows().length === 1) {
            row.querySelectorAll("input").forEach(function (input) {
              input.disabled = false;
              input.value = input.name === "piece_depth_in" ? "25.5" : "";
            });
            setCollapsed(row, false);
          } else {
            row.remove();
            var remaining = rows();
            var active = remaining[remaining.length - 1];
            if (active && !pieceReady(active)) setCollapsed(active, false);
            else collapseCompleted(null);
          }
          enablePieceInputs();
          renderSize();
        });
      });
      var edit = row.querySelector("[data-edit-piece]");
      if (edit) {
        edit.addEventListener("click", function () {
          expandOnly(row);
        });
      }
      var save = row.querySelector("[data-save-piece]");
      if (save) {
        save.addEventListener("click", function () {
          if (!pieceReady(row)) {
            if (note) note.textContent = "Enter a length and depth in inches for this piece.";
            return;
          }
          setCollapsed(row, true);
          collapseCompleted(null);
          enablePieceInputs();
          renderSize();
        });
      }
    }

    rows().forEach(function (row) {
      bindRow(row);
      if (pieceReady(row)) setCollapsed(row, true);
    });
    var open = null;
    rows().forEach(function (row) {
      if (!pieceReady(row)) open = row;
    });
    if (open) setCollapsed(open, false);
    else if (rows().length) {
      /* keep the last completed piece collapsed; Add a piece opens the next draft */
    }
    list.addEventListener("input", function () {
      renderSize();
    });
    if (splash) splash.addEventListener("input", renderSize);
    if (add && template && template.content) {
      add.addEventListener("click", function () {
        var current = null;
        rows().forEach(function (row) {
          if (!row.classList.contains("is-collapsed")) current = row;
        });
        if (current && !pieceReady(current)) {
          if (note) {
            note.textContent = "Finish this piece with a length and depth in inches.";
          }
          expandOnly(current);
          return;
        }
        if (current && pieceReady(current)) setCollapsed(current, true);
        collapseCompleted(null);
        list.appendChild(template.content.cloneNode(true));
        bindRow(list.lastElementChild);
        setCollapsed(list.lastElementChild, false);
        var length = list.lastElementChild.querySelector("[name=piece_length_in]");
        if (length) length.focus();
        enablePieceInputs();
        renderSize();
      });
    }
    var form = document.getElementById("estimate-form");
    if (form) {
      form.addEventListener("submit", function () {
        rows().forEach(function (row) {
          row.querySelectorAll("input").forEach(function (input) {
            input.disabled = false;
          });
        });
        var kept = 0;
        rows().forEach(function (row) {
          if (pieceReady(row)) kept += 1;
        });
        if (kept) {
          rows().forEach(function (row) {
            if (pieceBlank(row)) {
              row.querySelectorAll("input").forEach(function (input) {
                input.disabled = true;
              });
            }
          });
        }
      });
    }
    enablePieceInputs();
    renderSize();
  }

  function setupBookPrice() {
    var node = document.getElementById("book-prices");
    var material = document.getElementById("material_category");
    var output = document.getElementById("book-price");
    var priceInput = document.getElementById("installed_price");
    if (!node || !material || !output) return;
    var prices = [];
    try {
      prices = JSON.parse(node.textContent);
    } catch (err) {
      return;
    }

    function bandFor(category) {
      for (var i = 0; i < prices.length; i += 1) {
        if (prices[i].category === category) return prices[i];
      }
      return null;
    }

    function render() {
      var band = bandFor(material.value);
      if (!band || !band.min || !band.max) {
        output.textContent = band
          ? "No book price is on file for " + band.label + "."
          : "No book price is on file for this material.";
        if (priceInput && priceInput.getAttribute("data-book-filled") === "1") {
          priceInput.value = "";
          priceInput.removeAttribute("data-book-value");
        }
        return;
      }
      var thick = band.thickness ? " (" + band.thickness + ")" : "";
      output.textContent =
        "Book price for " + band.label + ": $" + band.min + "–$" + band.max + " per sq ft" + thick + ".";
      if (priceInput && priceInput.getAttribute("data-book-filled") === "1") {
        priceInput.value = band.min;
        priceInput.setAttribute("data-book-value", band.min);
      }
    }

    if (priceInput) {
      priceInput.addEventListener("input", function () {
        if (priceInput.value !== priceInput.getAttribute("data-book-value")) {
          priceInput.removeAttribute("data-book-filled");
        }
      });
    }
    material.addEventListener("change", render);
  }

  function readPayload() {
    var requestNode = document.getElementById("estimate-request");
    if (!requestNode) return null;
    try {
      return JSON.parse(requestNode.textContent);
    } catch (err) {
      return null;
    }
  }

  function writePayload(body) {
    var requestNode = document.getElementById("estimate-request");
    if (!requestNode || !body) return;
    requestNode.textContent = JSON.stringify(body);
  }

  function applyFormToPayload(body) {
    if (!body) return null;
    var next = JSON.parse(JSON.stringify(body));
    var name = fieldValue("customer_name");
    var project = fieldValue("project_name");
    var address = fieldValue("project_address");
    var state = fieldValue("project_state").toUpperCase();
    var materialName = fieldValue("material_name");
    var rate = dollarsToCents(fieldValue("installed_price"));
    next.customer = next.customer || {};
    if (name) next.customer.name = name;
    if (project) next.project_name = project;
    if (address) next.project_address = address;
    if (state) next.project_state = state;
    if (materialName) next.material_name = materialName;
    if (rate !== null) next.rate_cents_per_sq_ft = rate;
    var acknowledged = document.getElementById("quartz_disclosure_acknowledged");
    if (acknowledged && acknowledged.value === "true") {
      next.quartz_disclosure_acknowledged = true;
    }
    return next;
  }

  function renderDeposit(list, rows) {
    if (!list) return;
    list.innerHTML = "";
    (rows || []).forEach(function (row) {
      var item = document.createElement("li");
      var label = document.createElement("span");
      var amount = document.createElement("span");
      label.textContent = row.label || "";
      amount.textContent = row.amount || "";
      item.appendChild(label);
      item.appendChild(amount);
      list.appendChild(item);
    });
  }

  function setupTierChoice() {
    var buttons = document.querySelectorAll("button.option[data-tier]");
    var price = document.getElementById("installed_price");
    var color = document.getElementById("material_name");
    var status = document.getElementById("tier-choice");
    var firm = document.getElementById("firm-total");
    var material = document.getElementById("firm-material");
    var depositWrap = document.getElementById("firm-deposit-wrap");
    var depositList = document.getElementById("firm-deposit");
    var card = document.getElementById("firm-card");
    if (!buttons.length) return;
    buttons.forEach(function (button) {
      button.addEventListener("click", function () {
        buttons.forEach(function (other) {
          other.classList.remove("is-selected");
          other.setAttribute("aria-pressed", "false");
        });
        button.classList.add("is-selected");
        button.setAttribute("aria-pressed", "true");
        if (price && button.dataset.rate) {
          price.value = button.dataset.rate;
          price.removeAttribute("data-book-filled");
          price.removeAttribute("data-book-value");
        }
        if (color && button.dataset.color) color.value = button.dataset.color;
        if (firm && button.dataset.total) firm.textContent = button.dataset.total;
        if (material && button.dataset.color) material.textContent = button.dataset.color;
        var deposit = [];
        try {
          deposit = JSON.parse(button.dataset.deposit || "[]");
        } catch (err) {
          deposit = [];
        }
        if (depositWrap) depositWrap.hidden = !deposit.length;
        renderDeposit(depositList, deposit);
        if (card) {
          if (button.dataset.cardFee) {
            card.hidden = false;
            card.textContent =
              "Cash or Zelle is " +
              (button.dataset.cashTotal || button.dataset.total) +
              ". A card payment adds " +
              button.dataset.cardFee +
              " (card total " +
              button.dataset.cardTotal +
              ").";
          } else {
            card.hidden = true;
            card.textContent = "";
          }
        }
        var body = applyFormToPayload(readPayload());
        if (body) {
          var cents = button.dataset.rateCents
            ? Number(button.dataset.rateCents)
            : dollarsToCents(button.dataset.rate);
          if (cents !== null && isFinite(cents)) body.rate_cents_per_sq_ft = cents;
          if (button.dataset.color) body.material_name = button.dataset.color;
          writePayload(body);
        }
        if (status) {
          var label = button.dataset.tierLabel || button.dataset.tier;
          var named = button.dataset.color ? " (" + button.dataset.color + ")" : "";
          var rate = button.dataset.rate ? " at $" + button.dataset.rate + " per sq ft" : "";
          status.textContent = "Using the " + label + " option" + named + rate + ".";
        }
      });
    });
  }

  function setupWizard() {
    var root = document.querySelector("[data-estimate-root]");
    if (!root) return;
    var steps = root.querySelectorAll(".step[data-step]");
    var savePanel = document.getElementById("quote-actions");
    var progress = document.querySelectorAll("#wizard-progress [data-progress]");
    var current = 1;
    if (root.getAttribute("data-has-result") === "1") current = 3;
    else if (root.getAttribute("data-has-errors") === "1") current = 1;

    function show(step) {
      current = step;
      steps.forEach(function (section) {
        var active = Number(section.getAttribute("data-step")) === step;
        section.classList.toggle("is-active", active);
      });
      if (savePanel) savePanel.classList.toggle("is-active", step === 4);
      progress.forEach(function (item) {
        var n = Number(item.getAttribute("data-progress"));
        item.classList.toggle("is-current", n === step);
        item.classList.toggle("is-done", n < step);
      });
      var progressBar = document.getElementById("wizard-progress");
      if (progressBar) progressBar.scrollIntoView({ block: "start" });
      else window.scrollTo(0, 0);
    }

    function piecesReady() {
      var pieceRows = document.querySelectorAll("#piece-list [data-piece]");
      var ready = false;
      for (var i = 0; i < pieceRows.length; i += 1) {
        var labelNode = pieceRows[i].querySelector("[name=piece_label]");
        var lengthNode = pieceRows[i].querySelector("[name=piece_length_in]");
        var depthNode = pieceRows[i].querySelector("[name=piece_depth_in]");
        var label = labelNode ? String(labelNode.value || "").trim() : "";
        var lengthRaw = lengthNode ? String(lengthNode.value || "").trim() : "";
        var lengthIn = numberValue(lengthNode);
        var depthIn = numberValue(depthNode);
        if (isFinite(lengthIn) && isFinite(depthIn)) {
          ready = true;
          continue;
        }
        if (!label && !lengthRaw) continue;
        return false;
      }
      return ready;
    }

    root.addEventListener("click", function (event) {
      var next = event.target.closest("[data-next-step]");
      var prev = event.target.closest("[data-prev-step]");
      var edit = event.target.closest("[data-edit-job]");
      if (next) {
        if (current === 1 && !piecesReady()) {
          var note = document.getElementById("size-note");
          if (note) note.textContent = "Enter a length and depth in inches for at least one piece.";
          return;
        }
        show(Math.min(4, current + 1));
      } else if (prev) {
        show(Math.max(1, current - 1));
      } else if (edit) {
        show(1);
      }
    });

    var back = document.getElementById("back-to-estimate");
    if (back) {
      back.addEventListener("click", function () {
        show(root.getAttribute("data-has-result") === "1" ? 3 : 2);
      });
    }

    show(current);
  }

  function setFieldError(id, message) {
    var input = document.getElementById(id);
    var error = document.getElementById(id + "_error");
    if (input) input.setAttribute("aria-invalid", message ? "true" : "false");
    if (!error) return;
    error.hidden = !message;
    error.textContent = message || "";
  }

  function validateCustomer() {
    var missing = [];
    [
      ["customer_name", "Enter the customer name."],
      ["project_name", "Enter the project name."],
      ["project_address", "Enter the project address."],
    ].forEach(function (pair) {
      var value = fieldValue(pair[0]);
      setFieldError(pair[0], value ? "" : pair[1]);
      if (!value) missing.push(pair[0]);
    });
    if (missing.length) {
      var first = document.getElementById(missing[0]);
      if (first) first.focus();
      return false;
    }
    return true;
  }

  function setupQuotes() {
    var status = document.getElementById("quote-status");
    var actions = document.getElementById("quote-actions");
    var saveButton = document.getElementById("save-quote");
    if (!status || !actions) return;
    if (!saveButton || saveButton.tagName === "A") return;

    var quoteId = null;
    var approved = false;

    function say(message, isError) {
      status.textContent = message;
      status.className = isError ? "is-error" : "";
    }

    function goToLogin() {
      window.location.href = "/login?next=/estimate";
    }

    function placeholdersLeft(body) {
      var customer = body.customer || {};
      return (
        !customer.name ||
        customer.name === actions.dataset.placeholderName ||
        !body.project_name ||
        body.project_name === actions.dataset.placeholderProject ||
        !body.project_address ||
        body.project_address === actions.dataset.placeholderAddress
      );
    }

    function formatMoney(cents) {
      var sign = cents < 0 ? "-" : "";
      var abs = Math.abs(cents);
      var dollars = Math.floor(abs / 100);
      var remainder = String(abs % 100).padStart(2, "0");
      return sign + "$" + dollars.toLocaleString("en-US") + "." + remainder;
    }

    async function readDetail(response) {
      try {
        var body = await response.json();
        if (body && typeof body.detail === "string") return body.detail;
      } catch (err) {
        /* not JSON */
      }
      if (response.status === 503) {
        return "Quotes can't be saved right now because the database isn't available. You can still run an estimate on this page.";
      }
      return "That request didn't go through.";
    }

    async function callApi(path, options) {
      var headers = {};
      if (options.body) headers["Content-Type"] = "application/json";
      var response;
      try {
        response = await fetch(path, {
          method: options.method,
          headers: headers,
          credentials: "same-origin",
          body: options.body ? JSON.stringify(options.body) : undefined,
        });
      } catch (err) {
        say("The network request failed. Try again.", true);
        return null;
      }
      if (response.status === 401) {
        goToLogin();
        return null;
      }
      if (response.status === 402) {
        window.location.href = "/billing?needed=1";
        return null;
      }
      if (!response.ok) {
        say(await readDetail(response), true);
        return null;
      }
      return response;
    }

    saveButton.addEventListener("click", async function () {
      if (!validateCustomer()) {
        say("Add the customer name, project, and address to save this quote.", true);
        return;
      }
      var body = applyFormToPayload(readPayload());
      if (!body) {
        say("Run an estimate before saving a quote.", true);
        return;
      }
      writePayload(body);
      if (placeholdersLeft(body)) {
        say("Add the customer name, project, and address to save this quote.", true);
        return;
      }
      var response = await callApi("/v1/quotes", { method: "POST", body: body });
      if (!response) return;
      var savedQuote = await response.json();
      quoteId = savedQuote.id;
      approved = savedQuote.status === "approved";
      var total = typeof savedQuote.total_cents === "number" ? formatMoney(savedQuote.total_cents) : "";
      var label = savedQuote.quote_number || savedQuote.id;
      say("Saved draft " + label + (total ? " for " + total : "") + ".");
      var link = document.getElementById("saved-quote-link");
      if (link) {
        link.hidden = false;
        var anchor = link.querySelector("a");
        if (anchor) anchor.href = "/quotes/" + quoteId;
      }
    });

    document.getElementById("finalize-quote").addEventListener("click", async function () {
      if (!quoteId) {
        say("Save the quote before finalizing it.", true);
        return;
      }
      var response = await callApi("/v1/quotes/" + quoteId + "/approve", { method: "POST" });
      if (!response) return;
      var savedQuote = await response.json();
      approved = savedQuote.status === "approved";
      say(approved ? "Finalized. You can download the PDF." : "Saved, and it is not finalized yet.");
    });

    document.getElementById("download-pdf").addEventListener("click", async function () {
      if (!quoteId) {
        say("Save the quote before downloading the PDF.", true);
        return;
      }
      var path = "/v1/quotes/" + quoteId + "/pdf" + (approved ? "" : "?draft=true");
      var response = await callApi(path, { method: "GET" });
      if (!response) return;
      var blob = await response.blob();
      var url = URL.createObjectURL(blob);
      var link = document.createElement("a");
      link.href = url;
      link.download = "quote-" + quoteId + ".pdf";
      document.body.appendChild(link);
      link.click();
      link.remove();
      URL.revokeObjectURL(url);
      say(approved ? "Downloaded the quote PDF." : "Downloaded a draft PDF. Finalize the quote for a clean copy.");
    });
  }

  function setupQuartzDisclosure() {
    var material = document.getElementById("material_category");
    var modal = document.getElementById("quartz-disclosure-modal");
    var hidden = document.getElementById("quartz_disclosure_acknowledged");
    var check = document.getElementById("quartz-disclosure-check");
    var continueBtn = document.getElementById("quartz-continue");
    var switchBtn = document.getElementById("quartz-switch-natural");
    var form = document.getElementById("estimate-form");
    var fallback = document.getElementById("quartz-disclosure-fallback");
    if (!material || !modal || !hidden || !check || !continueBtn || !switchBtn) return;

    if (fallback) {
      fallback.querySelectorAll("input").forEach(function (input) {
        input.disabled = true;
      });
    }

    function acknowledged() {
      return hidden.value === "true";
    }

    function setAcknowledged(value) {
      hidden.value = value ? "true" : "";
    }

    function openModal() {
      check.checked = acknowledged();
      continueBtn.disabled = !check.checked;
      if (typeof modal.showModal === "function") modal.showModal();
      else modal.setAttribute("open", "open");
      var card = modal.querySelector(".disclosure-modal-card");
      var copy = document.getElementById("quartz-disclosure-copy");
      if (card) card.scrollTop = 0;
      if (copy) copy.scrollTop = 0;
      var title = document.getElementById("quartz-disclosure-title");
      if (title) title.focus();
    }

    function closeModal() {
      if (typeof modal.close === "function") modal.close();
      else modal.removeAttribute("open");
    }

    function maybePrompt() {
      if (material.value === "quartz" && !acknowledged()) openModal();
    }

    check.addEventListener("change", function () {
      continueBtn.disabled = !check.checked;
    });
    continueBtn.addEventListener("click", function () {
      if (!check.checked) return;
      setAcknowledged(true);
      closeModal();
    });
    switchBtn.addEventListener("click", function () {
      material.value = "granite";
      setAcknowledged(false);
      check.checked = false;
      continueBtn.disabled = true;
      material.dispatchEvent(new Event("change", { bubbles: true }));
      closeModal();
      material.focus();
    });
    modal.addEventListener("cancel", function (event) {
      event.preventDefault();
    });
    material.addEventListener("change", function () {
      if (material.value !== "quartz") {
        setAcknowledged(false);
        closeModal();
        return;
      }
      maybePrompt();
    });
    if (form) {
      form.addEventListener("submit", function (event) {
        if (material.value === "quartz" && !acknowledged()) {
          event.preventDefault();
          openModal();
        }
      });
    }
    var root = document.querySelector("[data-estimate-root]");
    if (root) {
      root.addEventListener("click", function (event) {
        var next = event.target.closest("[data-next-step]");
        if (!next) return;
        var step = next.closest("[data-step]");
        if (step && step.getAttribute("data-step") === "1") {
          window.setTimeout(maybePrompt, 0);
        }
      });
    }
  }

  setupPieces();
  setupBookPrice();
  setupTierChoice();
  setupWizard();
  setupQuotes();
  setupQuartzDisclosure();
})();
