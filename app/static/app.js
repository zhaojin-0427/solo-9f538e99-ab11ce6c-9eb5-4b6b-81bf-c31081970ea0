// 暗房排程页面的少量渐进增强：
// 1) 新建任务页：按“条带数量”显示/禁用对应录入行；
// 2) 任务详情页：把某条当前计划步骤预填到实曝登记表单。
(function () {
  "use strict";

  function initTargetForm() {
    var countSelect = document.getElementById("strip-count");
    var rows = Array.prototype.slice.call(document.querySelectorAll("[data-strip-row]"));
    if (!countSelect || rows.length === 0) return;

    function applyCount() {
      var count = parseInt(countSelect.value, 10) || rows.length;
      rows.forEach(function (row, idx) {
        var i = idx + 1;
        var visible = i <= count;
        row.classList.toggle("is-hidden", !visible);
        var input = row.querySelector(".target-input");
        if (input) {
          // 禁用多余行，使其不参与表单提交；服务端也会按 count 兜底截取
          input.disabled = !visible;
        }
      });
    }

    countSelect.addEventListener("change", applyCount);
    applyCount();
  }

  function initRecordPrefill() {
    var form = document.getElementById("record-form");
    if (!form) return;
    var opInput = document.getElementById("record-op-no");
    var startSelect = document.getElementById("record-start");
    var endSelect = document.getElementById("record-end");
    var secondsInput = document.getElementById("record-seconds");

    document.querySelectorAll(".js-fill-record").forEach(function (btn) {
      btn.addEventListener("click", function () {
        if (opInput) opInput.value = btn.getAttribute("data-op-no");
        if (startSelect) startSelect.value = btn.getAttribute("data-start");
        if (endSelect) endSelect.value = btn.getAttribute("data-end");
        if (secondsInput) secondsInput.value = btn.getAttribute("data-seconds");
        if (opInput) {
          opInput.focus();
          opInput.scrollIntoView({ behavior: "smooth", block: "center" });
        }
      });
    });

    // 起始条带变化时，若结束条带小于起始则自动顺延，保证区间合法
    if (startSelect && endSelect) {
      startSelect.addEventListener("change", function () {
        var s = parseInt(startSelect.value, 10);
        var e = parseInt(endSelect.value, 10);
        if (e < s) endSelect.value = String(Math.min(s + 2, endSelect.options.length));
      });
    }
  }

  function initTankConfirm() {
    var form = document.getElementById("confirm-form");
    if (!form) return;
    var checkAll = document.getElementById("check-all");
    var boxes = Array.prototype.slice.call(form.querySelectorAll(".js-job-check"));
    var counter = document.getElementById("selected-count");

    function refresh() {
      var n = boxes.filter(function (b) { return b.checked; }).length;
      if (counter) counter.textContent = String(n);
      if (checkAll) {
        checkAll.checked = boxes.length > 0 && n === boxes.length;
        checkAll.indeterminate = n > 0 && n < boxes.length;
      }
    }

    if (checkAll) {
      checkAll.addEventListener("change", function () {
        boxes.forEach(function (b) { b.checked = checkAll.checked; });
        refresh();
      });
    }
    boxes.forEach(function (b) { b.addEventListener("change", refresh); });
    refresh();
  }

  document.addEventListener("DOMContentLoaded", function () {
    initTargetForm();
    initRecordPrefill();
    initTankConfirm();
  });
})();
