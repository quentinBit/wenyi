import { Link } from "react-router-dom";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "../../api/client";
import { toast } from "../../lib/toast";
import { Button } from "../../components/ui/button";
import { useI18n } from "../../i18n";
import type { ReviewItem, ReviewLocation } from "../../api/types";
import { Badge } from "../../components/ui/badge";
import { StructuredData } from "../../components/ui/data";
import { text } from "./reviewData";

export function ReviewItemDetails({
  pid,
  item,
}: {
  pid: string;
  item: ReviewItem;
}) {
  const { t } = useI18n();
  const qc = useQueryClient();
  // Write an AI-suggested translation into the paragraph through the same guarded edit
  // API as manual edits: it is refused if the paragraph changed since the review.
  const adopt = useMutation({
    mutationFn: (target: string) =>
      api.editSegment(
        pid,
        item.location!.chapter,
        item.location!.segment_index,
        target,
        item.location!.current_target ?? null,
      ),
    onSuccess: () => {
      for (const key of ["review-run", "review-runs", "chapters"])
        qc.invalidateQueries({ queryKey: [key, pid] });
      toast.success("已寫入建議譯文");
    },
  });
  const supporting = (item.evidence || []).filter(
    (location) =>
      location.chapter !== item.location?.chapter ||
      location.segment_index !== item.location?.segment_index,
  );
  return (
    <div className="mt-4 space-y-5 text-sm">
      {item.location && (
        <section className="space-y-2">
          <h4 className="font-medium">{t("review.currentTexts")}</h4>
          <Passage location={item.location} />
          <Link
            className="inline-block underline underline-offset-4"
            to={`/projects/${pid}/proofreading/${item.location.chapter}?segment=${item.location.segment_index}`}
          >
            {t("review.openProofreading")}
          </Link>
        </section>
      )}
      {item.suggestion && (
        <p className="select-text whitespace-pre-wrap [overflow-wrap:anywhere]">
          {item.suggestion}
        </p>
      )}
      {!!item.changes?.length && (
        <section className="space-y-2">
          <h4 className="font-medium">{t("review.suggestedTranslation")}</h4>
          {item.changes.map((change, index) => {
            const suggested = text(change.suggested_target);
            const canAdopt =
              !!item.location &&
              !!suggested &&
              suggested !== item.location.current_target &&
              change.chapter === item.location.chapter &&
              change.index === item.location.text_index;
            return (
              <div key={index} className="space-y-2">
                <p className="select-text rounded-md bg-surface p-3 whitespace-pre-wrap [overflow-wrap:anywhere]">
                  {suggested || t("review.emptyTranslation")}
                </p>
                {canAdopt && (
                  <Button
                    variant="outline"
                    disabled={adopt.isPending}
                    onClick={() => {
                      if (window.confirm("用這段建議譯文取代目前的譯文？（會留下改動記錄）"))
                        adopt.mutate(suggested);
                    }}
                  >
                    採用此建議
                  </Button>
                )}
              </div>
            );
          })}
        </section>
      )}
      {!!item.publications?.length && (
        <section className="space-y-3">
          <h4 className="font-medium">{t("review.publication")}</h4>
          {item.publications.map((record, index) => {
            const applied = record.status === "applied";
            const failed =
              record.status === "failed" || record.status === "not_applied";
            const publication =
              record.publication && typeof record.publication === "object"
                ? (record.publication as Record<string, unknown>)
                : {};
            const published = applied && publication.status === "applied";
            const before = published ? publication.before : record.before;
            const after = published ? publication.target : record.after;
            const reason = publication.reason || record.reason;
            return (
              <div key={index} className="space-y-3 rounded-md border border-subtle p-3">
                <Badge
                  variant={
                    applied ? "success" : failed ? "destructive" : "secondary"
                  }
                >
                  {t(
                    applied
                      ? "review.fixed"
                      : failed
                        ? "review.failed"
                        : record.status === "not_applied_no_net_change"
                          ? "review.unchanged"
                          : "review.pending",
                  )}
                </Badge>
                {failed && (
                  <p className="text-muted-foreground">
                    {t(
                      reason === "formal_target_changed"
                        ? "review.targetChanged"
                        : "review.publicationFailed",
                    )}
                  </p>
                )}
                <div className="grid grid-cols-2 gap-4">
                  {typeof before === "string" && (
                    <TextBlock
                      label={t("review.beforeRevision")}
                      value={before}
                    />
                  )}
                  {typeof after === "string" && (
                    <TextBlock
                      label={t(
                        published
                          ? "review.writtenTranslation"
                          : applied
                            ? "review.revisionText"
                            : "review.proposedText",
                      )}
                      value={after}
                    />
                  )}
                </div>
              </div>
            );
          })}
        </section>
      )}
      {!!supporting.length && (
        <section className="space-y-3">
          <h4 className="font-medium">{t("review.supportingPassages")}</h4>
          {supporting.map((location) => (
            <div
              key={`${location.chapter}:${location.segment_index}`}
              className="space-y-2"
            >
              <p className="text-xs text-muted-foreground">
                {t("review.paragraph", {
                  title: location.chapter_title,
                  number: location.text_index + 1,
                })}
              </p>
              <Passage location={location} />
            </div>
          ))}
        </section>
      )}
      {item.issue?.evidence != null && (
        <StructuredData value={item.issue.evidence} />
      )}
    </div>
  );
}

function Passage({ location }: { location: ReviewLocation }) {
  const { t } = useI18n();
  return (
    <div className="grid grid-cols-2 gap-4 rounded-md bg-surface p-3">
      <TextBlock label={t("common.source")} value={location.source} />
      <TextBlock
        label={t("common.translation")}
        value={location.current_target ?? t("common.pending")}
      />
    </div>
  );
}

function TextBlock({ label, value }: { label: string; value: string }) {
  const { t } = useI18n();
  return (
    <div className="min-w-0 space-y-1">
      <p className="text-xs text-muted-foreground">{label}</p>
      <p className="select-text whitespace-pre-wrap leading-relaxed [overflow-wrap:anywhere]">
        {value || t("review.emptyTranslation")}
      </p>
    </div>
  );
}
