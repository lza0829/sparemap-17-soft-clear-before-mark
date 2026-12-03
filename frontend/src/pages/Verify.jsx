import React, { useEffect, useState } from "react";
import { api } from "../api";

export default function Verify() {
  const [rows, setRows] = useState([]);
  const [mode, setMode] = useState("");
  const [err, setErr] = useState("");

  const load = () => api("/核读").then(setRows).catch((e) => setErr(e.message));
  const loadMode = () => api("/核读/听法").then((d) => setMode(d.mode)).catch(() => {});
  useEffect(() => { load(); loadMode(); }, []);

  const refresh = async () => {
    setErr("");
    try {
      const data = await api("/核读/刷新", { method: "POST", body: "{}" });
      setRows(data);
    } catch (e) {
      setErr(e.message);
    }
  };

  const switchMode = async (m) => {
    setErr("");
    try {
      const d = await api("/核读/听法", { method: "POST", body: JSON.stringify({ mode: m }) });
      setMode(d.mode);
    } catch (e) {
      setErr(e.message);
    }
  };

  return (
    <section className="sheet">
      <h2>核读</h2>
      <div className="form-line">
        <button onClick={refresh}>刷新投影</button>
        <span className="mode-label">核读失败时写入听谁：</span>
        <button
          className={mode === "拒绝" ? "listen-on" : "ghost"}
          onClick={() => switchMode("拒绝")}
          title="最新核读投影判红则阻断本笔，映射/盘面保持写前"
        >
          听拒绝（红即挡写）
        </button>
        <button
          className={mode === "旁证" ? "listen-on" : "ghost"}
          onClick={() => switchMode("旁证")}
          title="核读红只作旁证，写入按映射口径裁决"
        >
          听旁证（映射裁决）
        </button>
        {mode && <span className="tag">当前听法 · {mode}</span>}
      </div>
      {err && <p className="err">{err}</p>}
      <table>
        <thead><tr><th>种类</th><th>引用</th><th>投影</th><th>时间</th></tr></thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.id}><td>{r.kind}</td><td>{r.ref_id}</td><td>{r.projection}</td><td>{r.at}</td></tr>
          ))}
        </tbody>
      </table>
    </section>
  );
}
