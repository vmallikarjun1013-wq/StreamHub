// StreamHub — small global UI enhancements.

document.addEventListener("DOMContentLoaded", () => {
  // Give the glass header a stronger shadow once the page is scrolled,
  // so it reads clearly over whatever content sits under it.
  const header = document.querySelector(".sh-header");
  if (header) {
    const onScroll = () => header.classList.toggle("is-scrolled", window.scrollY > 4);
    onScroll();
    window.addEventListener("scroll", onScroll, { passive: true });
  }

  // Auto-dismiss flash messages after a few seconds so they don't linger.
  document.querySelectorAll(".alert-dismissible").forEach((el) => {
    setTimeout(() => {
      const alert = window.bootstrap && window.bootstrap.Alert
        ? window.bootstrap.Alert.getOrCreateInstance(el)
        : null;
      if (alert) alert.close();
      else el.remove();
    }, 6000);
  });
});
