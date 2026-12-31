"use strict";
const grid = document.getElementById("grid");

// Minutes from midnight, for 14:30, 14.30 or 1430. Before 04:00 is the next morning.
function minutes(text) {
  const digits = text.replace(/[:.\s]/g, "");
  if (!/^\d{3,4}$/.test(digits)) return null;
  const hour = +digits.slice(0, -2), minute = +digits.slice(-2);
  if (hour > 23 || minute > 59) return null;
  return (hour < 4 ? hour + 24 : hour) * 60 + minute;
}

// Draw the runs the way they are shaded on paper, to compare with the scan at a glance.
function draw() {
  if (!grid) return;
  const runs = [...document.querySelectorAll(".row.run")].map(row => ({
    engine: row.querySelector("[name=run-engine]").value,
    start: minutes(row.querySelector("[name=run-start]").value),
    end: minutes(row.querySelector("[name=run-end]").value),
  })).filter(r => r.engine && r.start !== null && r.end > r.start);
  const first = Math.min(10, ...runs.map(r => Math.floor(r.start / 60)));
  const last = Math.max(18, ...runs.map(r => Math.ceil(r.end / 60)));
  const place = m => `${(m / 60 - first) / (last - first) * 100}%`;
  grid.style.setProperty("--boxes", (last - first) * 2);
  const line = (name, marks) => {
    const row = document.createElement("div"), label = document.createElement("span"), track = document.createElement("div");
    label.textContent = name;
    track.className = "track";
    track.append(...marks);
    row.append(label, track);
    return row;
  };
  const hours = [];
  for (let h = first; h < last; h++) {
    const mark = document.createElement("b");
    mark.textContent = h % 24;
    mark.style.left = place(h * 60);
    hours.push(mark);
  }
  grid.replaceChildren(line("", hours), ...grid.dataset.engines.split("|").map(engine =>
    line(engine, runs.filter(r => r.engine === engine).map(r => {
      const bar = document.createElement("i");
      bar.style.left = place(r.start);
      bar.style.width = `${(r.end - r.start) / 60 / (last - first) * 100}%`;
      return bar;
    }))));
}

let changed = false;
document.addEventListener("input", () => { changed = true; draw(); });
document.addEventListener("click", event => {
  const { add, confirm: question } = event.target.dataset;
  if (add) {
    const rows = document.getElementById(add), template = rows.querySelector("template");
    template.before(template.content.cloneNode(true));
    template.previousElementSibling.querySelector("input, select").focus();
  } else if ("remove" in event.target.dataset) {
    event.target.closest(".row").remove();
    changed = true;
    draw();
  } else if (question && !confirm(question)) {
    event.preventDefault();
  }
});
document.addEventListener("submit", event => {
  const question = event.target.dataset.confirm;
  if (question && !confirm(question)) event.preventDefault();
  else changed = false;
});
window.addEventListener("beforeunload", event => { if (changed) event.preventDefault(); });

// Zoom to where the scan was clicked.
document.querySelector(".scan")?.addEventListener("click", event => {
  if (event.target.tagName !== "IMG") return;
  const image = event.target, box = event.currentTarget, before = image.getBoundingClientRect();
  const x = (event.clientX - before.left) / before.width, y = (event.clientY - before.top) / before.height;
  box.classList.toggle("zoomed");
  const after = image.getBoundingClientRect(), frame = box.getBoundingClientRect();
  box.scrollLeft += after.left + x * after.width - frame.left - frame.width / 2;
  box.scrollTop += after.top + y * after.height - frame.top - frame.height / 2;
});
draw();
