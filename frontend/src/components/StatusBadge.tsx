import type { Classification } from '../api';

const CLASS_MAP: Record<string, string> = {
  verified: 'badge-verified',
  strong_match: 'badge-strong',
  mismatch: 'badge-mismatch',
  unverified: 'badge-unverified',
  missing: 'badge-missing',
  extra: 'badge-extra',
  duplicate_extra: 'badge-extra',
  ambiguous: 'badge-unverified',
  corrected: 'badge-corrected',
  dismissed: 'badge-dismissed',
  imported: 'badge-verified',
  partial: 'badge-unverified',
  not_imported: 'badge-missing',
};

const LABEL_MAP: Record<string, string> = {
  verified: 'Verified',
  strong_match: 'Strong match',
  mismatch: 'Mismatch',
  unverified: 'Unverified',
  missing: 'Missing',
  extra: 'Extra',
  duplicate_extra: 'Duplicate extra',
  ambiguous: 'Ambiguous',
  corrected: 'Corrected',
  dismissed: 'Dismissed',
  imported: 'Imported',
  partial: 'Partial',
  not_imported: 'Not imported',
};

export default function StatusBadge({
  classification,
  label,
}: {
  classification: Classification | string;
  label?: string;
}) {
  const cls = CLASS_MAP[classification] ?? 'badge-missing';
  const text = label ?? LABEL_MAP[classification] ?? classification;
  return <span className={`badge ${cls}`}>{text}</span>;
}
