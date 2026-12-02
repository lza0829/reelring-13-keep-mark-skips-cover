import React, { useEffect, useState } from "react";
import { api } from "../api";

export default function Segments() {
  const [rows, setRows] = useState([]);
  const [err, setErr] = useState("");

  const load = () => api("/片段").then(setRows).catch((e) => setErr(e.message));
  useEffect(() => { load(); }, []);

  const toggle = async (s) => {
    setErr("");
    try {
      await api(`/片段/${s.id}/留档`, {
        method: "POST",
        body: JSON.stringify({ archived: !s.archived }),
      });
      await load();
    } catch (e) {
      setErr(e.message);
    }
  };

  return (
    <section className="sheet">
      <h2>片段</h2>
      {err && <p className="err">{err}</p>}
      <table>
        <thead>
          <tr><th>机位</th><th>序号</th><th>槽</th><th>帧</th><th>文件</th><th>索引</th><th>留档</th><th>开写</th><th>封口</th><th></th></tr>
        </thead>
        <tbody>
          {rows.map((s) => (
            <tr key={s.id}>
              <td>{s.camera_name}</td>
              <td className="mono">{s.seq}</td>
              <td className="mono">{s.slot_no}</td>
              <td>{s.frames}</td>
              <td><span className={`tag tag-${s.state}`}>{s.state}</span></td>
              <td><span className={`tag tag-${s.index_state}`}>{s.index_state}</span></td>
              <td>{s.archived ? <span className="tag tag-留档">留档</span> : "—"}</td>
              <td className="mono">{s.opened_at}</td>
              <td className="mono">{s.sealed_at || "—"}</td>
              <td className="row-actions">
                {s.state === "已封口" && (
                  <button className="ghost" onClick={() => toggle(s)}>
                    {s.archived ? "撤留档" : "留档"}
                  </button>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </section>
  );
}
