(function () {
  "use strict";

  const workspace = document.querySelector("[data-workbench]");
  if (!workspace) return;
  const hasCards = Boolean(workspace.querySelector("[data-candidate-card]"));
  let view = "board";

  function showView(nextView) {
    view = nextView === "list" ? "list" : "board";
    workspace.querySelectorAll("[data-workbench-view]").forEach((button) => {
      button.setAttribute("aria-pressed", String(button.dataset.workbenchView === view));
    });
    workspace.querySelectorAll("[data-workbench-panel]").forEach((panel) => {
      panel.hidden = !hasCards || panel.dataset.workbenchPanel !== view;
    });
    try { localStorage.setItem("talentflow.workbench.view", view); } catch (_) { /* 无本地存储时仍可切换。 */ }
  }
  workspace.querySelectorAll("[data-workbench-view]").forEach((button) => {
    button.addEventListener("click", () => { showView(button.dataset.workbenchView); });
  });
  try { view = localStorage.getItem("talentflow.workbench.view") || "board"; } catch (_) { /* Use the default board. */ }
  showView(view);
})();
