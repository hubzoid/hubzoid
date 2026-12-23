// Who something comes from: a person with their initials and full name, or Dreaming
// with its own mark. The name links to that person (People, for those who
// manage an agent; else what they suggested) or to the Dreaming run.
import { createContext, useContext } from "react";
import { Sparkles } from "lucide-react";
import { t } from "../i18n/en";
import { enc } from "../lib/api";
import { useApp } from "../lib/app-context";
import { useNames } from "../lib/people";
import { UserAvatar, cx } from "./ui";

/** The agent the page is about, as it stands in a link. */
export const ByAgent = createContext<string | undefined>(undefined);

export const DREAMING_ACTOR = "hubzoid-dreaming";

export function By({ actor, run, size = 24 }: { actor: string; run?: number | null; size?: number }) {
  const app = useApp();
  const agent = useContext(ByAgent);
  const own = !actor || actor === "hubzoid";
  const dreaming = actor === DREAMING_ACTOR;
  const here = `/settings#/me/learnings?${agent ? `agent=${enc(agent)}&` : ""}`;
  const team = !app.isLocal && (app.isAdmin || !!app.user?.console);
  const href = own ? undefined : dreaming ? `${here}tab=dreamingRuns${run ? `&run=${run}` : ""}`
    : team ? `/settings#/people/${enc(actor)}` : `${here}tab=all&filter=all&find=${enc(actor)}`;
  const nameOf = useNames(undefined, own || dreaming ? [] : [actor]);
  const name = own ? "Hubzoid" : dreaming ? t.dreaming.title : nameOf(actor);
  const body = (
    <>
      {dreaming ? (
        <span className="hz-by-mark" style={{ width: size, height: size }} aria-hidden>
          <Sparkles size={Math.round(size * 0.6)} />
        </span>
      ) : (
        <UserAvatar name={name} size={size} />
      )}
      <b>{name}</b>
    </>
  );
  const props = {
    className: cx("hz-by", dreaming && "is-dreaming"),
    title: dreaming || own ? undefined : actor,
    "data-testid": "learning-by",
    "data-by": dreaming ? "dreaming" : "person",
  };
  return href ? <a {...props} href={href}>{body}</a> : <span {...props}>{body}</span>;
}
