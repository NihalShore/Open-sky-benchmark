/** Convert IVOA ObsCore em_min/em_max wavelength values from metres to micrometres. */
export function metresToMicrometres(value) {
  if (value === null || value === undefined || value === "") return null;
  const metres = Number(value);
  if (!Number.isFinite(metres) || metres < 0) return null;
  return metres * 1_000_000;
}
