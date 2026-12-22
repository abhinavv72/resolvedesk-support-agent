export const UNKNOWN_ORGANISATION = 'Organisation name unavailable';

const NUMERIC_LABEL = /^(?:(?:org(?:anisation|anization)?|organisation(?:\s+id)?|tenant|client)[\s:#-]*)?\d+$/i;

/** Display only. Internal IDs remain available for API scope and selection. */
export function organisationLabel(...labels: (string | null | undefined)[]): string {
  for (const label of labels) {
    const value = label?.trim();
    if (value && !NUMERIC_LABEL.test(value)) return value;
  }
  return UNKNOWN_ORGANISATION;
}

/** Hide explicit numeric tenant labels in generated/support evidence without changing record IDs. */
export function friendlyOrganisationText(text: string, label: string, orgId: number): string {
  return text.replace(/\b(?:organisation(?:\s+id)?|organization(?:\s+id)?|org(?:\s+id)?|tenant(?:\s+id)?)[\s:#-]+(\d+)\b/gi,
    (_, id: string) => Number(id) === orgId ? label : 'another organisation');
}
