const statusMessage = document.querySelector('[role="status"]');
let timer;
for (const link of document.querySelectorAll(".copy")) {
  link.addEventListener("click", async (event) => {
    if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey)
      return;
    event.preventDefault();
    try {
      await navigator.clipboard.writeText(link.href);
      statusMessage.textContent = "Link copied";
      clearTimeout(timer);
      timer = setTimeout(() => {
        statusMessage.textContent = "";
      }, 2200);
    } catch {
      window.prompt("Copy this link", link.href);
    }
  });
}
