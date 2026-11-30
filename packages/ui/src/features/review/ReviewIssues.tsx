import { useEffect, useState } from "react";
import { useI18n } from "../../i18n";
import type { ReviewItem } from "../../api/types";
import { Input, Label } from "../../components/ui/form";
import { Select, SelectItem } from "../../components/ui/select";
import { Badge } from "../../components/ui/badge";
import { ReviewItemDetails } from "./ReviewItemDetails";
import { itemStatuses, itemType } from "./reviewData";

const filterKey = (pid: string) => `wenyi.reviewFilter.${pid}`;

/** Keep the search text and status filter when the user leaves and returns to this page. */
function useRememberedFilter(pid: string) {
  const [filter, setFilter] = useState(() => {
    try {
      const saved = JSON.parse(sessionStorage.getItem(filterKey(pid)) || "{}");
      return {
        search: typeof saved.search === "string" ? saved.search : "",
        status:
          saved.status === "all" || saved.status in itemStatuses
            ? (saved.status as string)
            : "all",
      };
    } catch {
      return { search: "", status: "all" };
    }
  });
  useEffect(() => {
    try {
      sessionStorage.setItem(filterKey(pid), JSON.stringify(filter));
    } catch {
      /* storage unavailable: the filter just resets next time */
    }
  }, [pid, filter]);
  return [filter, setFilter] as const;
}

const confirmedKey = (pid: string, rid: string) =>
  `wenyi.reviewConfirmed.${pid}.${rid}`;

/** Items the reader confirmed by hand (e.g. "no error" notes); kept on this device only. */
function useConfirmed(pid: string, rid: string) {
  const [confirmed, setConfirmed] = useState<string[]>(() => {
    try {
      const saved = JSON.parse(localStorage.getItem(confirmedKey(pid, rid)) || "[]");
      return Array.isArray(saved) ? saved.filter((id) => typeof id === "string") : [];
    } catch {
      return [];
    }
  });
  const toggle = (id: string) =>
    setConfirmed((current) => {
      const next = current.includes(id)
        ? current.filter((entry) => entry !== id)
        : [...current, id];
      try {
        localStorage.setItem(confirmedKey(pid, rid), JSON.stringify(next));
      } catch {
        /* storage unavailable: the confirmation lasts until the page closes */
      }
      return next;
    });
  return [new Set(confirmed), toggle] as const;
}

export function ReviewIssues({
  pid,
  rid,
  items: rawItems,
}: {
  pid: string;
  rid: string;
  items: ReviewItem[];
}) {
  const { t } = useI18n();
  const [confirmed, toggleConfirmed] = useConfirmed(pid, rid);
  // A pending item the reader confirmed counts as written back.
  const items = rawItems.map((item) =>
    confirmed.has(item.id) && (item.status || "pending") === "pending"
      ? { ...item, status: "fixed" as const }
      : item,
  );
  const [filter, setFilter] = useRememberedFilter(pid);
  const { search, status } = filter;
  const setSearch = (value: string) =>
    setFilter((current) => ({ ...current, search: value }));
  const setStatus = (value: string) =>
    setFilter((current) => ({ ...current, status: value }));
  // Search the fields the user can actually see, not the JSON serialization: key
  // names, enum values and issue-id hashes made every query a near-full match
  // (audit I-2).
  const searchable = (item: ReviewItem) =>
    [
      item.detail,
      item.suggestion,
      item.location?.chapter_title,
      item.location?.source,
      item.location?.current_target,
      ...Object.values(item.issue || {}).filter(
        (value): value is string => typeof value === "string",
      ),
      ...(item.changes || []).flatMap((change) =>
        Object.values(change).filter((value): value is string => typeof value === "string"),
      ),
    ]
      .join(" ")
      .toLocaleLowerCase();
  const filtered = items.filter(
    (item) =>
      (status === "all" || item.status === status) &&
      searchable(item).includes(search.trim().toLocaleLowerCase()),
  );
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap gap-x-5 gap-y-2 text-sm">
        {Object.entries(itemStatuses).map(([value, { key }]) => {
          const count = items.filter(
            (item) => (item.status || "pending") === value,
          ).length;
          return (
            count > 0 && (
              <span key={value} className="text-muted-foreground">
                {t(key)}{" "}
                <strong className="ml-1 font-medium tabular-nums text-foreground">
                  {count}
                </strong>
              </span>
            )
          );
        })}
      </div>
      <div className="grid grid-cols-[minmax(0,1fr)_208px] gap-3">
        <div className="space-y-2">
          <Label htmlFor="issue-search">{t("review.searchIssues")}</Label>
          <Input
            id="issue-search"
            value={search}
            onChange={(event) => setSearch(event.target.value)}
          />
        </div>
        <div className="space-y-2">
          <Label htmlFor="issue-status">{t("review.filterStatus")}</Label>
          <Select
            id="issue-status"
            value={status}
            onValueChange={setStatus}
          >
            <SelectItem value="all">{t("review.allItems")}</SelectItem>
            {Object.entries(itemStatuses).map(([value, { key }]) => (
              <SelectItem key={value} value={value}>
                {t(key)}
              </SelectItem>
            ))}
          </Select>
        </div>
      </div>
      <ul aria-label={t("common.reviewIssues")} className="divide-y divide-subtle border-y border-subtle">
        {filtered.map((item) => {
          const state = itemStatuses[item.status || "pending"];
          const original = rawItems.find((entry) => entry.id === item.id);
          const canConfirm = (original?.status || "pending") === "pending";
          return (
            <li key={item.id} className="py-4 space-y-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-xs text-muted-foreground">
                  {item.location
                    ? t("review.paragraph", {
                        title: item.location.chapter_title,
                        number: item.location.text_index + 1,
                      })
                    : t("review.locationUnknown")}{" "}
                  · {t(itemType(item))}
                </span>
                {canConfirm ? (
                  <button
                    type="button"
                    className="cursor-pointer rounded-md"
                    aria-pressed={confirmed.has(item.id)}
                    title={confirmed.has(item.id) ? "再點一次取消確認" : "點一下確認此項已處理"}
                    onClick={() => toggleConfirmed(item.id)}
                  >
                    <Badge variant={state.tone}>{t(state.key)}</Badge>
                  </button>
                ) : (
                  <Badge variant={state.tone}>{t(state.key)}</Badge>
                )}
              </div>
              <p className="select-text text-sm whitespace-pre-wrap [overflow-wrap:anywhere]">
                {item.detail || t(itemType(item))}
              </p>
              <details>
                <summary className="w-fit cursor-pointer text-sm text-muted-foreground">
                  {t("review.issueDetails")}
                </summary>
                <ReviewItemDetails pid={pid} item={item} />
              </details>
            </li>
          );
        })}
      </ul>
      {!filtered.length && (
        <p className="text-sm text-muted-foreground">{t("list.noMatches")}</p>
      )}
    </div>
  );
}
