import { useEffect, useRef, useState } from "react";
import type { DevIdentity } from "../types";

interface Props {
  value: DevIdentity;
  onSave: (v: DevIdentity) => void;
  onClose: () => void;
}

/** Development only: simulates the identity headers the production gateway sets. */
export function DevIdentityDialog({ value, onSave, onClose }: Props) {
  const [v, setV] = useState(value);
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => { ref.current?.showModal(); }, []);
  const field = (k: keyof DevIdentity, label: string, hint: string) => (
    <label className="field">
      <span>{label}</span>
      <input value={v[k]} onChange={(e) => setV({ ...v, [k]: e.target.value })} />
      <small className="muted">{hint}</small>
    </label>
  );
  return (
    <dialog ref={ref} className="dialog" onClose={onClose}>
      <form method="dialog" onSubmit={() => onSave(v)}>
        <h2>Development identity</h2>
        <p className="muted small">Only the dev build sends these. In production the gateway sets them from the
          signed-in user, and the browser cannot change them.</p>
        {field("userId", "User id", "X-User-Id")}
        {field("roles", "Roles", "Comma-separated, e.g. admin or doctor,pii_viewer")}
        {field("clinicIds", "Clinic ids", "Comma-separated. Empty with no admin role = no data")}
        {field("hospitalIds", "Hospital ids", "Comma-separated, optional")}
        <div className="dialog-actions">
          <button type="button" className="btn btn-ghost" onClick={() => ref.current?.close()}>Cancel</button>
          <button type="submit" className="btn btn-primary">Save</button>
        </div>
      </form>
    </dialog>
  );
}
