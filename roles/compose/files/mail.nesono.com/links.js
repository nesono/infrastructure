const statusMessage = document.querySelector('[role="status"]');
const template = document.querySelector("#copy-link");
let timer;
for (const heading of document.querySelectorAll("h1[id], h2[id], h3[id]")) {
  const link = template.content.firstElementChild.cloneNode(true);
  link.href = "#" + heading.id;
  link.setAttribute("aria-label", "Copy link to " + heading.textContent.trim());
  heading.append(link);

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
