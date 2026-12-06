// JSON API client: same-origin session cookie; 401 sends to the login page.

export class ApiError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

export const offline = { value: false, listeners: [] };

function setOffline(value) {
  if (offline.value !== value) {
    offline.value = value;
    offline.listeners.forEach((fn) => fn(value));
  }
}

export async function api(method, path, body) {
  let response;
  try {
    response = await fetch(`/api${path}`, {
      method,
      credentials: "same-origin",
      headers: body === undefined ? {} : { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch (e) {
    setOffline(true);
    throw new ApiError(0, "Serveur injoignable");
  }
  setOffline(false);
  if (response.status === 401) {
    location.href = "/login";
    throw new ApiError(401, "Session expirée");
  }
  const text = await response.text();
  const data = text ? JSON.parse(text) : null;
  if (!response.ok) {
    const detail = data && (typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail));
    throw new ApiError(response.status, detail || `Erreur ${response.status}`);
  }
  return data;
}

export const get = (path) => api("GET", path);
export const post = (path, body = {}) => api("POST", path, body);
export const patch = (path, body) => api("PATCH", path, body);
export const put = (path, body) => api("PUT", path, body);
export const del = (path) => api("DELETE", path);

/** POST answering a file: saved by the browser under the name the server gives. Returns the response headers. */
export async function download(path, { method = "POST", fallback = "cartes.apkg" } = {}) {
  let response;
  try { response = await fetch(`/api${path}`, { method, credentials: "same-origin" }); }
  catch (e) { setOffline(true); throw new ApiError(0, "Serveur injoignable"); }
  if (response.status === 401) { location.href = "/login"; throw new ApiError(401, "Session expirée"); }
  if (!response.ok) {
    const data = await response.json().catch(() => null);
    throw new ApiError(response.status, (data && data.detail) || `Erreur ${response.status}`);
  }
  const link = document.createElement("a");
  link.href = URL.createObjectURL(await response.blob());
  const disposition = response.headers.get("Content-Disposition") || "";
  const encoded = /filename\*=utf-8''([^;]+)/i.exec(disposition);
  link.download = (encoded ? decodeURIComponent(encoded[1]) : (/filename="([^"]+)"/.exec(disposition) || [])[1]) || fallback;
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(link.href), 60000);
  return response.headers;
}

/** Upload with progress (fetch cannot report upload progress): a PDF, or an array of images (one document). */
export function upload(file, onProgress, url = null) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", url || (Array.isArray(file) ? "/api/documents/images" : "/api/documents"));
    xhr.upload.onprogress = (e) => e.lengthComputable && onProgress(e.loaded / e.total);
    xhr.onload = () => {
      let data = null;
      try { data = JSON.parse(xhr.responseText); } catch (e) { /* not JSON */ }
      if (xhr.status === 401) { location.href = "/login"; return; }
      if (xhr.status >= 200 && xhr.status < 300) resolve(data);
      else reject(new ApiError(xhr.status, (data && data.detail) || `Erreur ${xhr.status}`));
    };
    xhr.onerror = () => reject(new ApiError(0, "Serveur injoignable"));
    const form = new FormData();
    if (Array.isArray(file)) file.forEach((f) => form.append("files", f));
    else form.append("file", file);
    xhr.send(form);
  });
}
