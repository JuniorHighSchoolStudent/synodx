import { apiFetch } from './api';
import { buildAppUrl } from './routes';

export interface PlanListItem {
  plan_id?: string | null;
  plan_sha256?: string | null;
  state?: string | null;
  redacted?: boolean;
  blind_isolated?: boolean;
  r1_count?: number | null;
  required_seat_count?: number | null;
  has_approval_receipt?: boolean;
  approval_receipt?: Record<string, unknown> | null;
  conflicting?: boolean;
  [key: string]: unknown;
}

export interface PlanReviewsResponse {
  schema?: string;
  project_id?: string | null;
  plan_count?: number | null;
  plans: PlanListItem[];
  complete_scan?: boolean;
  conflicting_plan_ids?: string[];
  conflicting_plan_count?: number | null;
  pagination?: Record<string, unknown> | null;
  diagnostics?: Record<string, unknown> | null;
  [key: string]: unknown;
}

export interface PlanReviewDetailResponse extends PlanListItem {
  plan?: Record<string, unknown> | null;
  blind_r1_redacted?: boolean;
  blind_isolated?: boolean;
  r1_sealed?: boolean;
  r1_count?: number | null;
  r2_count?: number | null;
  required_seat_count?: number | null;
  required_seats?: string[];
  r1_reviews?: unknown[] | null;
  r1_submissions?: Record<string, unknown> | unknown[] | null;
  r2_reviews?: unknown[] | null;
  r2_submissions?: Record<string, unknown> | unknown[] | null;
  r1_submitted_count?: number | null;
  r1_bundle_sha256?: string | null;
  approval_receipt_digest?: string | null;
  approval_receipt?: Record<string, unknown> | null;
  ambiguous_plan_id?: boolean;
  unverified_plan_id_uniqueness?: boolean;
  matched_version_count?: number | null;
  conflicting_version_count?: number | null;
  matched_plan_sha256s?: string[];
  conflicting_plan_sha256s?: string[];
  diagnostics?: Record<string, unknown> | null;
  [key: string]: unknown;
}

export function fetchPlanReviews(
  projectId?: string,
  opts?: { offset?: number; limit?: number },
  signal?: AbortSignal,
): Promise<PlanReviewsResponse> {
  return apiFetch<PlanReviewsResponse>(
    buildAppUrl('/api/v1/plan-reviews', {
      project: projectId,
      offset: opts?.offset !== undefined ? String(opts.offset) : undefined,
      limit: opts?.limit !== undefined ? String(opts.limit) : undefined,
    }),
    { signal },
  );
}

export function fetchPlanReviewDetail(
  projectId: string | undefined,
  planId: string,
  opts?: { planSha256?: string },
  signal?: AbortSignal,
): Promise<PlanReviewDetailResponse> {
  return apiFetch<PlanReviewDetailResponse>(
    buildAppUrl(`/api/v1/plan-reviews/${encodeURIComponent(planId)}`, {
      project: projectId,
      plan_sha256: opts?.planSha256,
    }),
    { signal },
  );
}
