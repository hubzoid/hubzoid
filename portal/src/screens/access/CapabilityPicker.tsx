import { useId, useState } from "react";
import { Checkbox, Tag, Typography } from "antd";
import type { Permission } from "../../api";
import { capabilityNotes, groupCapabilities, splitSections } from "../../lib/format";
import type { Lock } from "./plan";
import { CapabilityGroup, CapabilitySection, HelpText, HelpToggle } from "./AccessParts";

const { Text } = Typography;

/** Groups that are always open: entry ("Use this agent") and removable leftovers. */
const ALWAYS_OPEN = new Set(["hub", "obsolete"]);

/** Labels for what the viewer can't change and needn't act on: shown quietly.
 *  Only an unlabelled lock (blocked, awaiting approval, your own access) warns. */
const QUIET: ReadonlySet<string> = new Set([
  "Required",
  "Included",
  "No longer available",
  "Inherited",
  "Outside your access",
  "Admins only",
]);

/** Which groups are open, and which show capabilities not set up in this
 *  agent. Owned by the caller so it survives Back from review. */
export type PickerView = { open: string[]; unset: string[] };
export const EMPTY_VIEW: PickerView = { open: [], unset: [] };

const flip = (keys: string[], key: string) =>
  keys.includes(key) ? keys.filter((k) => k !== key) : [...keys, key];

/** A short configuration status next to the label: missing or not checked. */
function ConfigStatus({ p }: { p?: Permission }) {
  if (!p || p.obsolete || p.available === true || p.available === undefined) return null;
  return (
    <Text type={p.available === false ? "warning" : "secondary"} className="capability-status">
      {p.status || (p.available === false ? "Not configured" : "Not checked")}
    </Text>
  );
}

export function CapabilityRow({
  p,
  checked,
  lock,
  publicOnly,
  problem,
  onChange,
}: {
  p: Permission;
  checked: boolean;
  lock: Lock;
  publicOnly: boolean;
  problem?: string;
  onChange: (on: boolean) => void;
}) {
  const [helpOpen, setHelpOpen] = useState(false);
  const helpId = useId();
  const problemId = useId();
  const quiet = !!lock?.label && QUIET.has(lock.label);
  const help = [
    p.description,
    ...capabilityNotes(p),
    lock?.reason,
    !lock && publicOnly ? "Held through “Everyone signed in”. A direct grant keeps access if that is removed." : undefined,
  ].filter(Boolean).join(" ");
  return (
    <div className="capability" data-permission={p.permission}>
      <div className="capability-row">
        <Checkbox
          checked={checked}
          disabled={!!lock && !problem}
          aria-invalid={problem ? true : undefined}
          aria-describedby={problem ? problemId : undefined}
          onChange={(e) => onChange(e.target.checked)}
        >
          <span className="capability-title">
            <Text className="capability-label">{p.label}</Text>
            {p.sensitive && <Tag color="orange">Sensitive</Tag>}
            <ConfigStatus p={p} />
          </span>
        </Checkbox>
        {lock && (
          <Text type={quiet ? "secondary" : "warning"} className="capability-state">
            {lock.label ?? "Locked"}
          </Text>
        )}
        {!lock && publicOnly && <Text type="secondary" className="capability-state">Public</Text>}
        {help && (
          <HelpToggle label={p.label} open={helpOpen} controls={helpId} onToggle={() => setHelpOpen((o) => !o)} />
        )}
      </div>
      {problem && (
        <Text type="danger" id={problemId} className="capability-problem">
          {problem}
        </Text>
      )}
      {help && (
        <HelpText id={helpId} open={helpOpen}>
          {help}
        </HelpText>
      )}
    </div>
  );
}

/**
 * The one list for choosing a person's capabilities in an agent, used by Edit
 * access, Give access and both Add user forms so they can't drift apart.
 * Grouped for reading only; every row is the same control. Grants for tools
 * that no longer exist (`held` but not in `permissions`) sit in their own group
 * so they stay removable, never grantable.
 */
export function CapabilityPicker({
  idPrefix = "",
  label,
  permissions,
  held = [],
  isChecked,
  lockOf,
  publicOnly,
  problems = {},
  onToggle,
  view,
  onView,
}: {
  /** Keeps ids unique when several agents' lists share a page. */
  idPrefix?: string;
  /** Accessible name of the list. */
  label: string;
  /** The agent's catalog, in its own order. */
  permissions: Permission[];
  /** What the person holds now (obsolete grants are shown only when held). */
  held?: string[];
  isChecked: (p: Permission) => boolean;
  lockOf: (p: Permission) => Lock;
  publicOnly?: (p: Permission) => boolean;
  problems?: Record<string, string>;
  onToggle: (p: Permission, on: boolean) => void;
  view: PickerView;
  onView: (v: PickerView) => void;
}) {
  const groups = groupCapabilities(permissions, held);
  return (
    <div className="capabilities" role="group" aria-label={label}>
      {groups.map((g) => {
        const gid = `${idPrefix}${g.key}`;
        // Not set up in this agent and not held: out of the way until asked
        // for, so the list shows what can actually be used (founder review).
        const ready = (p: Permission) =>
          p.obsolete || p.available !== false || isChecked(p) || !!problems[p.permission];
        const unset = g.items.filter((p) => !ready(p));
        const showUnset = view.unset.includes(g.key);
        const items = showUnset ? g.items : g.items.filter(ready);
        return (
          <CapabilityGroup
            key={g.key}
            id={gid}
            title={g.title}
            collapsible={!ALWAYS_OPEN.has(g.key)}
            open={view.open.includes(g.key)}
            onToggle={() => onView({ ...view, open: flip(view.open, g.key) })}
            // Held or chosen here; an included one comes with entry and isn't a choice.
            selected={g.items.filter((p) => p.default !== "included" && isChecked(p)).length}
            // Configuration is separate from permission: held but can't run yet.
            unconfigured={g.items.filter((p) => !p.obsolete && p.available === false && isChecked(p)).length}
            problems={g.items.filter((p) => problems[p.permission]).length}
          >
            {/* Sub-headings (From chat, Workflows) only group rows for
                reading; counts stay with the group. */}
            {splitSections(items).map((s) => (
              <CapabilitySection key={s.key} id={`${gid}-${s.key}`} title={s.title}>
                {s.items.map((p) => (
                  <CapabilityRow
                    key={p.permission}
                    p={p}
                    checked={isChecked(p)}
                    lock={lockOf(p)}
                    publicOnly={publicOnly?.(p) ?? false}
                    problem={problems[p.permission]}
                    onChange={(on) => onToggle(p, on)}
                  />
                ))}
              </CapabilitySection>
            ))}
            {unset.length > 0 && (
              <button type="button" className="hz-cap-unset" aria-expanded={showUnset}
                onClick={() => onView({ ...view, unset: flip(view.unset, g.key) })}>
                {showUnset
                  ? "Hide what isn’t set up here"
                  : `${unset.length} more not set up in this agent`}
              </button>
            )}
          </CapabilityGroup>
        );
      })}
    </div>
  );
}
