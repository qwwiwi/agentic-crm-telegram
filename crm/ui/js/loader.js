// The data loader: an isometric line cube that assembles face by face. Pure SVG + CSS (.loader in app.css).
const LOADER_LABEL = "[ЗАГРУЗКА]";

// The three faces of the cube (viewBox 0 0 48 48, top vertex at 24,5); each slides in from its own side over a
// faint wire frame of the whole cube, so the silhouette stays a cube at every moment.
const FACES = [
  ["top", "M24 5 40 14.3 24 23.6 8 14.3Z"],
  ["left", "M8 14.3 24 23.6V42L8 32.7Z"],
  ["right", "M40 14.3 24 23.6V42L40 32.7Z"],
];

export function loaderMarkSvg() {
  return `<svg class="loader-mark" viewBox="0 0 48 48" width="48" height="48" aria-hidden="true" focusable="false">`
    + `<path class="loader-shadow" d="M24 37 40 46.3M24 37 8 46.3"/>`
    + `<path class="loader-frame" d="M24 5 40 14.3V32.7L24 42 8 32.7V14.3ZM8 14.3 24 23.6 40 14.3M24 23.6V42"/>`
    + FACES.map(([k, d]) => `<path class="loader-face loader-${k}" d="${d}"/>`).join("")
    + "</svg>";
}

export function loaderHtml() {
  return `<div class="loader loader-compact" role="status" aria-live="polite">${loaderMarkSvg()}`
    + `<span class="loader-text"><span class="loader-label">${LOADER_LABEL}</span></span></div>`;
}
