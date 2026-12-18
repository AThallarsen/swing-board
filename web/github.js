// Starting this repo's workflows from the browser, with a fine-grained token saved on this device.
export const ghToken = () => localStorage.getItem("sbGh") || "";
export const setGhToken = (t) => (t ? localStorage.setItem("sbGh", t) : localStorage.removeItem("sbGh"));

export function repo() {
  // https://<owner>.github.io/<repo>/ ; for local testing set localStorage.sbRepo = "owner/repo"
  const o = localStorage.getItem("sbRepo");
  if (o) { const [owner, name] = o.split("/"); return { owner, name, full: o }; }
  const owner = location.hostname.split(".")[0];
  const name = location.pathname.split("/").filter(Boolean)[0] || "swing-board";
  return { owner, name, full: `${owner}/${name}` };
}

function headers() {
  return { Authorization: `Bearer ${ghToken()}`, Accept: "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28" };
}

export async function ghDispatch(workflow, inputs) {
  if (!ghToken()) throw new Error("Add a GitHub token in Settings first.");
  const r = repo();
  const res = await fetch(`https://api.github.com/repos/${r.owner}/${r.name}/actions/workflows/${workflow}/dispatches`, {
    method: "POST", headers: { ...headers(), "Content-Type": "application/json" }, body: JSON.stringify({ ref: "main", inputs }),
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error(`GitHub said ${res.status}: ${body.message || res.statusText}`);
  }
}

export async function latestRun(workflow, since) {
  const r = repo();
  const res = await fetch(`https://api.github.com/repos/${r.owner}/${r.name}/actions/workflows/${workflow}/runs?per_page=5`, { headers: headers() });
  if (!res.ok) return null;
  const runs = (await res.json()).workflow_runs || [];
  return runs.find((x) => new Date(x.created_at).getTime() >= since - 15000) || null;
}
