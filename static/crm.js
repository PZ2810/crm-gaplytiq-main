const followupForm = document.querySelector("[data-followup]");

if (followupForm) {
  const button = followupForm.querySelector("button");

  followupForm.addEventListener("submit", () => {
    button.disabled = true;
    button.textContent = "Requesting…";
  });

  window.addEventListener("pageshow", (event) => {
    if (event.persisted && button.textContent === "Requesting…") {
      button.disabled = false;
      button.textContent = "Request follow-up";
    }
  });
}
