/* Панель: таймер, поллинг кода, мелкие удобства. Без зависимостей. */
(function () {
  "use strict";

  function fmt(seconds) {
    var s = Math.max(0, Math.floor(seconds));
    var m = Math.floor(s / 60);
    var r = s % 60;
    return m + ":" + (r < 10 ? "0" : "") + r;
  }

  // --- таймер ожидания -----------------------------------------------------
  var timerEl = document.getElementById("order-timer");
  if (timerEl) {
    var left = parseInt(timerEl.getAttribute("data-seconds"), 10) || 0;
    timerEl.textContent = fmt(left);
    var tick = setInterval(function () {
      left -= 1;
      if (left <= 0) {
        clearInterval(tick);
        timerEl.textContent = "0:00";
        return;
      }
      timerEl.textContent = fmt(left);
    }, 1000);
  }

  // --- поллинг статуса заказа ---------------------------------------------
  var panel = document.querySelector("[data-order-id]");
  if (panel) {
    var orderId = panel.getAttribute("data-order-id");
    var polling = true;

    var poll = function () {
      if (!polling) return;
      fetch("/app/order/" + orderId + ".json", { headers: { "Accept": "application/json" } })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (data) {
          if (!data) return;
          if (data.status === "done" && data.code) {
            polling = false;
            var body = document.getElementById("order-body");
            if (body) {
              body.innerHTML = '<div class="code-wrap"><div class="code" id="order-code"></div>' +
                '<button class="btn btn-ghost btn-sm" data-copy="order-code">Скопировать</button></div>' +
                '<p class="muted small">Код получен. Номер больше не будет выдан под этот сервис.</p>';
              var codeEl = document.getElementById("order-code");
              if (codeEl) codeEl.textContent = data.code;
              bindCopy(body);
            }
            var actions = panel.querySelector(".order-actions form");
            if (actions) actions.remove();
            return;
          }
          if (data.status === "cancelled" || data.status === "expired" || data.status === "error") {
            polling = false;
            window.location.reload();
            return;
          }
          var t = document.getElementById("order-timer");
          if (t) t.setAttribute("data-seconds", data.seconds_left);
        })
        .catch(function () { /* сеть моргнула — попробуем в следующий раз */ });
    };

    setInterval(poll, 2500);
    setTimeout(poll, 1200);
  }

  // --- копирование ---------------------------------------------------------
  function bindCopy(root) {
    var nodes = (root || document).querySelectorAll("[data-copy]");
    Array.prototype.forEach.call(nodes, function (btn) {
      if (btn.dataset.bound) return;
      btn.dataset.bound = "1";
      btn.addEventListener("click", function () {
        var target = document.getElementById(btn.getAttribute("data-copy"));
        if (!target) return;
        var text = target.textContent.trim();
        var done = function () {
          var old = btn.textContent;
          btn.textContent = "Скопировано";
          setTimeout(function () { btn.textContent = old; }, 1500);
        };
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(text).then(done, done);
        } else {
          var area = document.createElement("textarea");
          area.value = text;
          document.body.appendChild(area);
          area.select();
          try { document.execCommand("copy"); } catch (e) {}
          document.body.removeChild(area);
          done();
        }
      });
    });
  }
  bindCopy(document);

  // --- подтверждение опасных действий -------------------------------------
  Array.prototype.forEach.call(document.querySelectorAll("[data-confirm]"), function (form) {
    form.addEventListener("submit", function (e) {
      if (!window.confirm(form.getAttribute("data-confirm"))) e.preventDefault();
    });
  });

  // --- быстрые суммы пополнения -------------------------------------------
  var amountInput = document.getElementById("topup-amount");
  Array.prototype.forEach.call(document.querySelectorAll(".chip[data-amount]"), function (chip) {
    chip.addEventListener("click", function () {
      if (amountInput) {
        amountInput.value = chip.getAttribute("data-amount");
        amountInput.focus();
      }
    });
  });

  // --- обновление цен в каталоге ------------------------------------------
  var catalog = document.getElementById("catalog");
  if (catalog) {
    setInterval(function () {
      fetch("/app/catalog.json", { headers: { "Accept": "application/json" } })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (data) {
          if (!data || !data.services) return;
          data.services.forEach(function (s) {
            var card = catalog.querySelector('[data-service="' + s.id + '"]');
            if (!card) return;
            var price = card.querySelector(".service-price");
            if (price) price.textContent = s.price_text;
          });
          var stamp = document.getElementById("catalog-updated");
          if (stamp) stamp.textContent = "обновлено " + new Date().toLocaleTimeString("ru-RU");
        })
        .catch(function () {});
    }, 45000);
  }
})();
