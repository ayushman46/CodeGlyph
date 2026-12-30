/** localStorage, or null where there is none (tests) or it is blocked. */
export const browserStorage = () => {
  try {
    return typeof window !== 'undefined' && window.localStorage ? window.localStorage : null;
  } catch {
    return null;
  }
};
