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
     Confirmations avant envoi de formulaire
     ------------------------------------------------------------------------ */
  function initConfirmations() {
    document.querySelectorAll("form[data-confirm]").forEach(function (form) {
      form.addEventListener("submit", function (event) {
        var message = form.getAttribute("data-confirm") || "Confirmer cette action ?";
        if (!window.confirm(message)) {
          event.preventDefault();
        }
      });
    });
  }

  /* ------------------------------------------------------------------------
     Notifications : fermeture
     ------------------------------------------------------------------------ */
  function initDismiss() {
    document.querySelectorAll("[data-dismiss]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var alert = btn.closest(".alert");
        if (!alert) {
          return;
        }
        var container = alert.parentElement;
        alert.remove();
        if (container && container.classList.contains("flashes") && !container.children.length) {
          container.remove();
        }
      });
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
     Démarrage
     ------------------------------------------------------------------------ */
  function boot() {
    initSidebar();
    initConfirmations();
    initDismiss();
    initPasswordToggles();
    initPrint();
    initInvoiceForm();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
