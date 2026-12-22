import type { AuthoringDataset, AuthoringDiscoveryJob, AuthoringGenerationJob } from '../types'

const terminalAuthoringStates = new Set(['registered', 'formal_released', 'archived', 'deleted'])

/** Review is independent from release metadata, which is collected after approval. */
export function canSubmitAuthoringReview(
  authoringDatasetId: string | null | undefined,
  reviewer: string,
): boolean {
  return Boolean(authoringDatasetId && reviewer.trim())
}

/** Give the mouse-only publication flow a useful name without requiring typing. */
export function defaultAuthoringReleaseName(filename: string): string {
  return filename.replace(/\.docx$/i, '').trim()
}

/** The private provenance record must never reopen as a product-flow draft. */
export function latestResumableAuthoringDataset(
  datasets: AuthoringDataset[],
): AuthoringDataset | null {
  return datasets
    .filter((item) => !terminalAuthoringStates.has(item.state) && !(item.formal_release_ids?.length))
    .sort((left, right) => right.updated_at.localeCompare(left.updated_at))[0] ?? null
}

/** Prefer live work, otherwise retain the newest completed job's diagnostics. */
export function visibleGenerationJob(
  jobs: AuthoringGenerationJob[],
): AuthoringGenerationJob | null {
  return jobs.find((job) => job.state === 'queued' || job.state === 'running') ?? jobs[0] ?? null
}

/** Prefer live source discovery, otherwise retain the newest job diagnostic. */
export function visibleDiscoveryJob(
  jobs: AuthoringDiscoveryJob[],
): AuthoringDiscoveryJob | null {
  return jobs.find((job) => job.state === 'queued' || job.state === 'running') ?? jobs[0] ?? null
}

export function generationJobProgress(job: AuthoringGenerationJob | null): {
  completed: number
  running: number
  succeeded: number
  failed: number
  total: number
} {
  if (!job) return { completed: 0, running: 0, succeeded: 0, failed: 0, total: 0 }
  const running = job.items.filter((item) => item.state === 'running').length
  const succeeded = job.items.filter((item) => item.state === 'succeeded').length
  const failed = job.items.filter((item) => item.state === 'failed').length
  const cancelled = job.items.filter((item) => item.state === 'cancelled').length
  return { completed: succeeded + failed + cancelled, running, succeeded, failed, total: job.items.length }
}
