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
     Formulaire de facture : lignes dynamiques et totaux en direct
     ------------------------------------------------------------------------ */
  function formatNumber(value) {
    var number = Math.round(Number(value) || 0);
    var sign = number < 0 ? "-" : "";
    var digits = String(Math.abs(number));
    return sign + digits.replace(/\B(?=(\d{3})+(?!\d))/g, " ");
  }

  function formatFcfa(value) {
    return formatNumber(value) + " FCFA";
  }

  function parseAmount(value) {
    var raw = String(value == null ? "" : value).trim().replace(/[\s\u00a0\u202f_]/g, "");
    if (!/^\d+$/.test(raw)) {
      return 0;
    }
    var number = parseInt(raw, 10);
    return isFinite(number) ? number : 0;
  }

  function parseRate(value) {
    var raw = String(value == null ? "" : value).trim().replace(",", ".");
    if (!raw) {
      return 0;
    }
    var number = parseFloat(raw);
    if (!isFinite(number) || number < 0) {
      return 0;
    }
    return Math.min(number, 100);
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
    var MAX_LINES = 60;

    if (!tbody || !template) {
      return;
    }

    var summary = {
      subtotal: form.querySelector('[data-summary="subtotal"]'),
      discount: form.querySelector('[data-summary="discount"]'),
      rate: form.querySelector('[data-summary="rate"]'),
      tax: form.querySelector('[data-summary="tax"]'),
      total: form.querySelector('[data-summary="total"]')
    };

    function rowTotal(row) {
      var qtyInput = row.querySelector("[data-line-qty]");
      var priceInput = row.querySelector("[data-line-price]");
      var quantity = Math.max(0, parseInt(parseAmount(qtyInput ? qtyInput.value : "0"), 10) || 0);
      var price = parseAmount(priceInput ? priceInput.value : "0");
      return quantity * price;
    }

    function updateLine(row) {
      var target = row.querySelector("[data-line-total]");
      if (target) {
        target.textContent = formatFcfa(rowTotal(row));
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
      var rate = parseRate(taxInput ? taxInput.value.replace(",", ".") : "0");
      var taxable = subtotal - appliedDiscount;
      var tax = taxable > 0 ? Math.round((taxable * rate) / 100) : 0;
      if (taxable === 0 || rate === 0) {
        tax = 0;
      }
      var total = taxable + tax;

      if (summary.subtotal) {
        summary.subtotal.textContent = formatFcfa(subtotal);
      }
      if (summary.discount) {
        summary.discount.textContent = "- " + formatFcfa(appliedDiscount);
      }
      if (summary.rate) {
        summary.rate.textContent = taxInput && taxInput.value.trim() !== "" ? taxInput.value.trim() : "0";
      }
      if (summary.tax) {
        summary.tax.textContent = formatFcfa(tax);
      }
      if (summary.total) {
        summary.total.textContent = formatFcfa(total);
      }

      if (addButton) {
        var atLimit = rows.length >= MAX_LINES;
        addButton.disabled = atLimit;
        addButton.title = atLimit ? "Maximum " + MAX_LINES + " lignes atteint." : "";
      }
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
