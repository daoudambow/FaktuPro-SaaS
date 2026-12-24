/* ==========================================================================
   FaktuPro — interactions de l'interface (aucun script inline, CSP stricte)
   ========================================================================== */
(function () {
  "use strict";

  /* ------------------------------------------------------------------------
     Menu latéral mobile
     ------------------------------------------------------------------------ */
  function initSidebar() {
    var body = document.body;
    var toggles = document.querySelectorAll("[data-sidebar-toggle]");
    var closers = document.querySelectorAll("[data-sidebar-close]");

    function openSidebar() {
      body.classList.add("sidebar-open");
      var firstLink = document.querySelector("#app-sidebar .nav-link");
      if (firstLink) {
        firstLink.focus();
      }
    }

    function closeSidebar() {
      body.classList.remove("sidebar-open");
    }

    toggles.forEach(function (btn) {
      btn.addEventListener("click", function () {
        if (body.classList.contains("sidebar-open")) {
          closeSidebar();
        } else {
          openSidebar();
        }
      });
    });

    closers.forEach(function (el) {
      el.addEventListener("click", closeSidebar);
    });

    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && body.classList.contains("sidebar-open")) {
        closeSidebar();
      }
    });

    window.addEventListener("resize", function () {
      if (window.innerWidth > 1024) {
        closeSidebar();
      }
    });
  }

  /* ------------------------------------------------------------------------
     Confirmations accessibles (sans window.confirm) et retours d'envoi
     ------------------------------------------------------------------------ */
  var confirmState = null;
  var pendingButtons = [];

  function ensureConfirmDialog() {
    if (confirmState) {
      return confirmState;
    }
    var overlay = document.createElement("div");
    overlay.className = "confirm-overlay";
    overlay.hidden = true;
    overlay.innerHTML =
      '<div class="confirm-dialog" role="alertdialog" aria-modal="true" aria-labelledby="fp-confirm-title" aria-describedby="fp-confirm-message" tabindex="-1">' +
        '<div class="confirm-head">' +
          '<span class="confirm-icon" data-confirm-icon aria-hidden="true">' +
            '<svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3 2.8 19h18.4L12 3z"/><path d="M12 9v4.5"/><path d="M12 17h.01"/></svg>' +
          '</span>' +
          '<h2 id="fp-confirm-title" data-confirm-title></h2>' +
        '</div>' +
        '<p class="confirm-message" id="fp-confirm-message" data-confirm-message></p>' +
        '<div class="confirm-actions">' +
          '<button type="button" class="btn btn-secondary" data-confirm-cancel>Annuler</button>' +
          '<button type="button" class="btn btn-primary" data-confirm-ok-button>Confirmer</button>' +
        '</div>' +
      '</div>';
    document.body.appendChild(overlay);

    confirmState = {
      overlay: overlay,
      dialog: overlay.querySelector(".confirm-dialog"),
      title: overlay.querySelector("[data-confirm-title]"),
      message: overlay.querySelector("[data-confirm-message]"),
      cancel: overlay.querySelector("[data-confirm-cancel]"),
      ok: overlay.querySelector("[data-confirm-ok-button]"),
      icon: overlay.querySelector("[data-confirm-icon]"),
      form: null,
      submitter: null,
      lastFocus: null
    };

    confirmState.cancel.addEventListener("click", function () {
      closeConfirm(false);
    });
    confirmState.ok.addEventListener("click", function () {
      closeConfirm(true);
    });
    overlay.addEventListener("mousedown", function (event) {
      if (event.target === overlay) {
        closeConfirm(false);
      }
    });
    document.addEventListener("keydown", function (event) {
      if (!confirmState.overlay.hidden) {
        if (event.key === "Escape") {
          event.preventDefault();
          closeConfirm(false);
        } else if (event.key === "Tab") {
          trapConfirmFocus(event);
        }
      }
    });
    return confirmState;
  }

  function trapConfirmFocus(event) {
    if (!confirmState) {
      return;
    }
    var focusables = confirmState.dialog.querySelectorAll("button, [href], input, select, textarea, [tabindex]:not([tabindex='-1'])");
    var list = [];
    focusables.forEach(function (el) {
      if (!el.disabled && el.offsetParent !== null) {
        list.push(el);
      }
    });
    if (!list.length) {
      event.preventDefault();
      confirmState.dialog.focus();
      return;
    }
    var first = list[0];
    var last = list[list.length - 1];
    var active = document.activeElement;
    if (!confirmState.dialog.contains(active)) {
      event.preventDefault();
      first.focus();
    } else if (event.shiftKey && active === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && active === last) {
      event.preventDefault();
      first.focus();
    }
  }

  function openConfirm(form, submitter) {
    var state = ensureConfirmDialog();
    if (!state.overlay.hidden) {
      return;
    }
    state.form = form;
    state.submitter = submitter || null;
    state.lastFocus = document.activeElement;
    state.title.textContent = form.getAttribute("data-confirm-title") || "Confirmation";
    state.message.textContent = form.getAttribute("data-confirm") || "Confirmer cette action ?";
    state.ok.textContent = form.getAttribute("data-confirm-ok") || "Confirmer";
    var danger = form.getAttribute("data-confirm-variant") === "danger";
    state.ok.className = "btn " + (danger ? "btn-danger" : "btn-primary");
    state.icon.classList.toggle("confirm-icon-info", !danger);
    state.icon.classList.toggle("confirm-icon-danger", danger);
    state.overlay.hidden = false;
    document.body.classList.add("confirm-open");
    state.cancel.focus();
  }

  function closeConfirm(confirmed) {
    if (!confirmState || confirmState.overlay.hidden) {
      return;
    }
    var form = confirmState.form;
    var submitter = confirmState.submitter;
    var lastFocus = confirmState.lastFocus;
    confirmState.overlay.hidden = true;
    document.body.classList.remove("confirm-open");
    confirmState.form = null;
    confirmState.submitter = null;
    confirmState.lastFocus = null;

    if (confirmed && form) {
      form.dataset.confirmed = "1";
      if (typeof form.requestSubmit === "function") {
        try {
          if (submitter && form.contains(submitter)) {
            form.requestSubmit(submitter);
          } else {
            form.requestSubmit();
          }
        } catch (err) {
          applyPendingState(form, submitter);
          form.submit();
        }
      } else {
        applyPendingState(form, submitter);
        form.submit();
      }
      window.setTimeout(function () {
        delete form.dataset.confirmed;
      }, 0);
    } else if (lastFocus && typeof lastFocus.focus === "function") {
      lastFocus.focus();
    }
  }

  function findSubmitButton(form, submitter) {
    if (submitter && (submitter.tagName === "BUTTON" || submitter.tagName === "INPUT")) {
      return submitter;
    }
    var active = document.activeElement;
    if (active && form.contains(active) &&
        (active.tagName === "BUTTON" || (active.tagName === "INPUT" && (active.type === "submit" || active.type === "image")))) {
      return active;
    }
    return form.querySelector('button[type="submit"]:not(:disabled), button:not([type]):not(:disabled), input[type="submit"]:not(:disabled), input[type="image"]:not(:disabled)');
  }

  function setButtonPending(button) {
    if (!button || button._fpPending) {
      return;
    }
    var record = {
      button: button,
      mode: "prepend",
      nodes: [],
      spinner: null,
      value: null,
      wasDisabled: button.disabled
    };
    button._fpPending = record;
    if (button.tagName === "INPUT") {
      record.mode = "input";
      record.value = button.value;
      button.value = "Veuillez patienter…";
    } else {
      var spinner = document.createElement("span");
      spinner.className = "btn-spinner";
      spinner.setAttribute("aria-hidden", "true");
      record.spinner = spinner;
      var showLabel = button.classList.contains("btn") &&
        !button.classList.contains("btn-sm") &&
        !button.classList.contains("icon-btn");
      var hasText = button.textContent.trim() !== "";
      var replaceContent = showLabel || button.classList.contains("icon-btn") || !hasText;
      if (replaceContent) {
        record.mode = "replace";
        while (button.firstChild) {
          record.nodes.push(button.firstChild);
          button.removeChild(button.firstChild);
        }
        button.appendChild(spinner);
        if (showLabel) {
          var label = document.createElement("span");
          label.textContent = "Veuillez patienter…";
          button.appendChild(label);
        }
      } else {
        button.insertBefore(spinner, button.firstChild);
      }
    }
    button.disabled = true;
    button.classList.add("is-pending");
    button.setAttribute("aria-busy", "true");
    pendingButtons.push(record);
  }

  function applyPendingState(form, submitter) {
    form.classList.add("is-submitting");
    form.setAttribute("aria-busy", "true");
    setButtonPending(findSubmitButton(form, submitter));
  }

  function restorePendingState() {
    pendingButtons.forEach(function (record) {
      var button = record.button;
      if (!button) {
        return;
      }
      if (record.mode === "input") {
        button.value = record.value;
      } else if (record.mode === "replace") {
        while (button.firstChild) {
          button.removeChild(button.firstChild);
        }
        record.nodes.forEach(function (node) {
          button.appendChild(node);
        });
      } else if (record.spinner && record.spinner.parentNode) {
        record.spinner.remove();
      }
      button.disabled = record.wasDisabled;
      button.classList.remove("is-pending");
      button.removeAttribute("aria-busy");
      delete button._fpPending;
    });
    pendingButtons = [];
    document.querySelectorAll("form.is-submitting").forEach(function (form) {
      form.classList.remove("is-submitting");
      form.removeAttribute("aria-busy");
      delete form.dataset.submitting;
      delete form.dataset.confirmed;
    });
  }

  function initForms() {
    document.addEventListener("submit", function (event) {
      var form = event.target;
      if (!form || form.tagName !== "FORM") {
        return;
      }
      var method = (form.getAttribute("method") || "get").toLowerCase();
      if (method !== "post" || event.defaultPrevented) {
        return;
      }
      if (form.dataset.submitting === "1") {
        event.preventDefault();
        return;
      }
      if (form.hasAttribute("data-confirm") && form.dataset.confirmed !== "1") {
        event.preventDefault();
        openConfirm(form, event.submitter || null);
        return;
      }
      form.dataset.submitting = "1";
      applyPendingState(form, event.submitter || null);
    });
    window.addEventListener("pageshow", restorePendingState);
  }

  /* ------------------------------------------------------------------------
     Notifications : fermeture et disparition automatique (5 secondes)
     ------------------------------------------------------------------------ */
  function removeAlert(alert) {
    if (!alert || !alert.parentElement) {
      return;
    }
    var container = alert.parentElement;
    alert.remove();
    if (container.classList.contains("flashes") && !container.children.length) {
      container.remove();
    }
  }

  function hideAlert(alert) {
    if (!alert || !alert.isConnected || alert.classList.contains("is-leaving")) {
      return;
    }
    alert.classList.add("is-leaving");
    window.setTimeout(function () {
      removeAlert(alert);
    }, 260);
  }

  function initFlashes() {
    document.querySelectorAll(".flashes .alert").forEach(function (alert) {
      var closeBtn = alert.querySelector("[data-dismiss]");
      var remaining = 5000;
      var startedAt = 0;
      var timer = null;

      function clearTimer() {
        if (timer) {
          window.clearTimeout(timer);
          timer = null;
        }
      }

      function schedule() {
        clearTimer();
        startedAt = Date.now();
        timer = window.setTimeout(function () {
          timer = null;
          hideAlert(alert);
        }, remaining);
      }

      function pause() {
        if (!timer) {
          return;
        }
        clearTimer();
        remaining -= (Date.now() - startedAt);
        if (remaining < 0) {
          remaining = 0;
        }
      }

      function resume() {
        if (remaining > 0) {
          schedule();
        }
      }

      if (closeBtn) {
        closeBtn.addEventListener("click", function () {
          clearTimer();
          hideAlert(alert);
        });
      }
      alert.addEventListener("mouseenter", pause);
      alert.addEventListener("mouseleave", resume);
      alert.addEventListener("focusin", pause);
      alert.addEventListener("focusout", function (event) {
        if (!alert.contains(event.relatedTarget)) {
          resume();
        }
      });
      schedule();
    });
  }

  /* ------------------------------------------------------------------------
     Affichage / masquage d'un mot de passe
     ------------------------------------------------------------------------ */
  function initPasswordToggles() {
    document.querySelectorAll("[data-toggle-password]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var selector = btn.getAttribute("data-toggle-password");
        if (!selector) {
          return;
        }
        var input = document.querySelector(selector);
        if (!input) {
          return;
        }
        var show = input.type === "password";
        input.type = show ? "text" : "password";
        btn.textContent = show ? "Masquer" : "Afficher";
        btn.setAttribute("aria-label", show ? "Masquer le mot de passe" : "Afficher le mot de passe");
      });
    });
  }

  /* ------------------------------------------------------------------------
     Impression
     ------------------------------------------------------------------------ */
  function initPrint() {
    document.querySelectorAll("[data-print]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        window.print();
      });
    });
  }

  /* ------------------------------------------------------------------------
     Formulaire de facture : lignes dynamiques et totaux multidevises
     ------------------------------------------------------------------------ */
  function formatAmount(major, decimals, symbol) {
    var number = Number(major) || 0;
    var sign = number < 0 ? "-" : "";
    var rendered = Math.abs(number).toLocaleString("fr-FR", {
      minimumFractionDigits: decimals,
      maximumFractionDigits: decimals
    });
    return sign + rendered + (symbol ? " " + symbol : "");
  }

  function initInvoiceForm() {
    var form = document.querySelector("[data-invoice-form]");
    if (!form) {
      return;
    }

    var tbody = form.querySelector("[data-lines-body]");
    var template = document.getElementById("line-template");
    var addButton = form.querySelector("[data-add-line]");
    var discountInput = form.querySelector("[data-discount]");
    var taxInput = form.querySelector("[data-tax-rate]");
    var currencySelect = form.querySelector("[data-currency-select]");
    var rateNote = form.querySelector("[data-rate-text]");
    var MAX_LINES = 60;

    if (!tbody || !template) {
      return;
    }

    var baseCode = form.getAttribute("data-base-code") || "";
    var baseDecimals = parseInt(form.getAttribute("data-base-decimals") || "0", 10) || 0;
    var currency = {
      code: form.getAttribute("data-currency-code") || baseCode,
      decimals: parseInt(form.getAttribute("data-currency-decimals") || "0", 10) || 0,
      symbol: form.getAttribute("data-currency-symbol") || "",
      rate: parseFloat(form.getAttribute("data-exchange-rate") || "1") || 1
    };

    var summary = {
      subtotal: form.querySelector('[data-summary="subtotal"]'),
      discount: form.querySelector('[data-summary="discount"]'),
      rate: form.querySelector('[data-summary="rate"]'),
      tax: form.querySelector('[data-summary="tax"]'),
      total: form.querySelector('[data-summary="total"]')
    };

    function scale(decimals) {
      return Math.pow(10, decimals);
    }

    function formatMinor(minor) {
      return formatAmount(Number(minor) / scale(currency.decimals), currency.decimals, currency.symbol);
    }

    function parseAmount(value) {
      var raw = String(value == null ? "" : value).trim()
        .replace(/[\s\u00a0\u202f_]/g, "")
        .replace(",", ".");
      if (!/^\d+(\.\d+)?$/.test(raw)) {
        return 0;
      }
      var number = parseFloat(raw);
      if (!isFinite(number)) {
        return 0;
      }
      return Math.round(number * scale(currency.decimals));
    }

    function amountValue(minor) {
      return (Number(minor) / scale(currency.decimals)).toFixed(currency.decimals);
    }

    function convertMinor(minor, from, to) {
      var baseMajor = (Number(minor) / scale(from.decimals)) * (from.rate || 1);
      return Math.round((baseMajor / (to.rate || 1)) * scale(to.decimals));
    }

    function rowTotal(row) {
      var qtyInput = row.querySelector("[data-line-qty]");
      var priceInput = row.querySelector("[data-line-price]");
      var quantity = Math.max(0, parseInt(qtyInput ? qtyInput.value : "0", 10) || 0);
      var price = parseAmount(priceInput ? priceInput.value : "0");
      return quantity * price;
    }

    function updateLine(row) {
      var target = row.querySelector("[data-line-total]");
      if (target) {
        target.textContent = formatMinor(rowTotal(row));
      }
    }

    function updateSummary() {
      var rows = tbody.querySelectorAll("tr");
      var subtotal = 0;
      rows.forEach(function (row) {
        var value = rowTotal(row);
        updateLine(row);
        subtotal += value;
      });

      var rawDiscount = parseAmount(discountInput ? discountInput.value : "0");
      var appliedDiscount = Math.min(rawDiscount, subtotal);
      if (appliedDiscount < 0) {
        appliedDiscount = 0;
      }
      var rate = parseFloat(taxInput ? String(taxInput.value).replace(",", ".") : "0");
      if (!isFinite(rate) || rate < 0) {
        rate = 0;
      }
      rate = Math.min(rate, 100);
      var taxable = subtotal - appliedDiscount;
      var tax = taxable > 0 ? Math.round((taxable * rate) / 100) : 0;
      if (taxable === 0 || rate === 0) {
        tax = 0;
      }
      var total = taxable + tax;

      if (summary.subtotal) {
        summary.subtotal.textContent = formatMinor(subtotal);
      }
      if (summary.discount) {
        summary.discount.textContent = "- " + formatMinor(appliedDiscount);
      }
      if (summary.rate) {
        summary.rate.textContent = taxInput && String(taxInput.value).trim() !== "" ? String(taxInput.value).trim() : "0";
      }
      if (summary.tax) {
        summary.tax.textContent = formatMinor(tax);
      }
      if (summary.total) {
        summary.total.textContent = formatMinor(total);
      }

      if (addButton) {
        var atLimit = rows.length >= MAX_LINES;
        addButton.disabled = atLimit;
        addButton.title = atLimit ? "Maximum " + MAX_LINES + " lignes atteint." : "";
      }
    }

    function stepFor(decimals) {
      return decimals > 0 ? "0." + new Array(decimals).join("0") + "1" : "1";
    }

    function syncCurrencyMeta() {
      form.setAttribute("data-currency-code", currency.code);
      form.setAttribute("data-currency-decimals", String(currency.decimals));
      form.setAttribute("data-currency-symbol", currency.symbol);
      form.setAttribute("data-exchange-rate", String(currency.rate));

      form.querySelectorAll("[data-currency-symbol]").forEach(function (el) {
        el.textContent = currency.symbol;
      });
      form.querySelectorAll("[data-currency-code-label]").forEach(function (el) {
        el.textContent = currency.code;
      });

      var step = stepFor(currency.decimals);
      var mode = currency.decimals > 0 ? "decimal" : "numeric";
      tbody.querySelectorAll("[data-line-price]").forEach(function (el) {
        el.setAttribute("step", step);
        el.setAttribute("inputmode", mode);
      });
      if (discountInput) {
        discountInput.setAttribute("step", step);
        discountInput.setAttribute("inputmode", mode);
      }
      if (rateNote) {
        rateNote.textContent = currency.code === baseCode
          ? "Facture dans la devise de base (" + baseCode + ")."
          : "1 " + currency.code + " = " + currency.rate + " " + baseCode + ".";
      }
    }

    function refreshProductPrices() {
      tbody.querySelectorAll("[data-line-product]").forEach(function (select) {
        Array.prototype.forEach.call(select.options, function (option) {
          var baseMinor = option.getAttribute("data-price-base");
          if (!option.value || baseMinor === null || baseMinor === "") {
            return;
          }
          var baseMajor = Number(baseMinor) / scale(baseDecimals);
          var converted = Math.round((baseMajor / (currency.rate || 1)) * scale(currency.decimals));
          option.setAttribute("data-price", amountValue(converted));
        });
      });
    }

    function applyCurrency(next) {
      var old = currency;
      var convertedPrices = [];
      tbody.querySelectorAll("[data-line-price]").forEach(function (input) {
        convertedPrices.push([input, parseAmount(input.value)]);
      });
      var convertedDiscount = discountInput ? parseAmount(discountInput.value) : 0;

      currency = next;
      convertedPrices.forEach(function (pair) {
        pair[0].value = amountValue(convertMinor(pair[1], old, next));
      });
      if (discountInput) {
        discountInput.value = amountValue(convertMinor(convertedDiscount, old, next));
      }

      syncCurrencyMeta();
      refreshProductPrices();
      updateSummary();
    }

    function wireRow(row) {
      var select = row.querySelector("[data-line-product]");
      var descInput = row.querySelector("[data-line-description]");
      var qtyInput = row.querySelector("[data-line-qty]");
      var priceInput = row.querySelector("[data-line-price]");

      if (select) {
        select.addEventListener("change", function () {
          var option = select.options[select.selectedIndex];
          if (option && option.value) {
            if (descInput) {
              descInput.value = option.getAttribute("data-name") || descInput.value;
              var productDescription = option.getAttribute("data-description");
              if (productDescription) {
                descInput.title = productDescription;
              }
            }
            if (priceInput) {
              priceInput.value = option.getAttribute("data-price") || priceInput.value;
            }
          }
          updateSummary();
        });
      }

      [qtyInput, priceInput].forEach(function (input) {
        if (!input) {
          return;
        }
        input.addEventListener("input", function () {
          updateLine(row);
          updateSummary();
        });
        input.addEventListener("change", updateSummary);
      });
    }

    function wireRemove(row) {
      var button = row.querySelector("[data-remove-line]");
      if (!button) {
        return;
      }
      button.addEventListener("click", function () {
        var rows = tbody.querySelectorAll("tr");
        if (rows.length <= 1) {
          // Conserver une ligne vide plutôt que de laisser un tableau sans ligne.
          var select = row.querySelector("[data-line-product]");
          var descInput = row.querySelector("[data-line-description]");
          var qtyInput = row.querySelector("[data-line-qty]");
          var priceInput = row.querySelector("[data-line-price]");
          if (select) {
            select.value = "";
          }
          if (descInput) {
            descInput.value = "";
            descInput.removeAttribute("title");
          }
          if (qtyInput) {
            qtyInput.value = "1";
          }
          if (priceInput) {
            priceInput.value = "";
          }
        } else {
          row.remove();
        }
        updateSummary();
      });
    }

    tbody.querySelectorAll("tr").forEach(function (row) {
      wireRow(row);
      wireRemove(row);
    });

    if (addButton) {
      addButton.addEventListener("click", function () {
        if (tbody.querySelectorAll("tr").length >= MAX_LINES) {
          return;
        }
        var fragment = template.content.cloneNode(true);
        var row = fragment.querySelector("tr");
        if (!row) {
          return;
        }
        tbody.appendChild(fragment);
        wireRow(row);
        wireRemove(row);
        updateSummary();
        var firstField = row.querySelector("select, input");
        if (firstField) {
          firstField.focus();
        }
      });
    }

    [discountInput, taxInput].forEach(function (input) {
      if (!input) {
        return;
      }
      input.addEventListener("input", updateSummary);
      input.addEventListener("change", updateSummary);
    });

    if (currencySelect) {
      currencySelect.addEventListener("change", function () {
        var option = currencySelect.options[currencySelect.selectedIndex];
        if (!option) {
          return;
        }
        applyCurrency({
          code: option.value,
          decimals: parseInt(option.getAttribute("data-decimals") || "0", 10) || 0,
          symbol: option.getAttribute("data-symbol") || "",
          rate: parseFloat(option.getAttribute("data-rate") || "1") || 1
        });
      });
    }

    syncCurrencyMeta();
    refreshProductPrices();
    updateSummary();
  }

  /* ------------------------------------------------------------------------
     Recherche instantanée côté client (listes clients et produits)
     ------------------------------------------------------------------------ */
  function normalizeSearchText(value) {
    var text = String(value || "").toLowerCase();
    if (typeof text.normalize === "function") {
      text = text.normalize("NFD").replace(/[\u0300-\u036f]/g, "");
    }
    return text.replace(/œ/g, "oe").replace(/æ/g, "ae");
  }

  function initLiveSearch() {
    document.querySelectorAll("form[data-live-search]").forEach(function (form) {
      var input = form.querySelector("[data-live-search-input]");
      var table = document.querySelector("[data-live-search-table]");
      if (!input || !table) {
        return;
      }
      var status = document.querySelector("[data-live-search-status]");
      var reset = form.querySelector("[data-live-search-reset]");
      var emptyRow = table.querySelector(".search-empty-row");
      var rows = [];
      table.querySelectorAll("tbody tr[data-search-text]").forEach(function (row) {
        rows.push({
          row: row,
          text: normalizeSearchText(row.getAttribute("data-search-text") || row.textContent)
        });
      });
      var pages = parseInt(form.getAttribute("data-live-search-pages") || "1", 10) || 1;
      var total = parseInt(form.getAttribute("data-live-search-total") || String(rows.length), 10) || rows.length;
      var singular = form.getAttribute("data-live-search-item") || "résultat";
      var plural = singular + "s";
      var serverQuery = input.value.trim() !== "";
      var timer = null;

      function countLabel(count) {
        if (count === 0) {
          return "Aucun " + singular + " affiché";
        }
        return count + " " + (count > 1 ? plural : singular) + " affiché" + (count > 1 ? "s" : "");
      }

      function applyFilter() {
        var terms = normalizeSearchText(input.value).trim().split(/\s+/).filter(Boolean);
        var queryActive = terms.length > 0;
        var visible = 0;
        rows.forEach(function (item) {
          var show = !queryActive || terms.every(function (term) {
            return item.text.indexOf(term) !== -1;
          });
          item.row.hidden = !show;
          if (show) {
            visible++;
          }
        });
        if (emptyRow) {
          emptyRow.hidden = !(queryActive && visible === 0);
          if (queryActive && visible === 0) {
            var cell = emptyRow.querySelector("td");
            if (cell) {
              cell.textContent = pages > 1
                ? "Aucun résultat sur cette page. Appuyez sur Entrée pour lancer la recherche sur les " + total + " " + plural + "."
                : "Aucun résultat pour cette recherche.";
            }
          }
        }
        if (status) {
          if (!queryActive) {
            status.hidden = true;
            status.textContent = "";
          } else {
            status.textContent = pages > 1
              ? countLabel(visible) + " sur cette page · " + total + " " + (total > 1 ? plural : singular) + " au total"
              : countLabel(visible);
            status.hidden = false;
          }
        }
        if (reset) {
          reset.hidden = !(queryActive || serverQuery);
        }
      }

      function scheduleFilter() {
        if (timer) {
          clearTimeout(timer);
        }
        timer = setTimeout(function () {
          timer = null;
          applyFilter();
        }, 250);
      }

      input.addEventListener("input", scheduleFilter);
      input.addEventListener("search", scheduleFilter);

      if (reset) {
        reset.addEventListener("click", function (event) {
          if (serverQuery) {
            return;
          }
          event.preventDefault();
          if (timer) {
            clearTimeout(timer);
            timer = null;
          }
          input.value = "";
          applyFilter();
          input.focus();
        });
      }
    });
  }

  /* ------------------------------------------------------------------------
     Démarrage
     ------------------------------------------------------------------------ */
  function boot() {
    initSidebar();
    initFlashes();
    initForms();
    initPasswordToggles();
    initPrint();
    initInvoiceForm();
    initLiveSearch();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
