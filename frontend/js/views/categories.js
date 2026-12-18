/* Discovery categories as the product names them.
 *
 * Industry-target categories are the backend's own ids (industry_targets
 * .category); `platform` marks the categories where a platform filter is
 * meaningful, so unrelated categories never show it. */

export const TARGET_CATEGORIES = [
  { id: "playlist_curator", label: "Playlist curators", singular: "playlist curator",
    lead: "Spotify, Apple Music and independent playlist curators with a published way to pitch.",
    platform: true },
  { id: "influencer_creator", label: "Influencers & creators", singular: "creator",
    lead: "Music influencers and content creators who feature new releases.",
    platform: true },
  { id: "music_blog", label: "Music blogs", singular: "music blog",
    lead: "Blogs and publications that review, premiere or feature independent music." },
  { id: "label_ar", label: "Labels & A&R", singular: "label or A&R contact",
    lead: "Record labels and A&R representatives with a source-backed submission route." },
  { id: "festival_event", label: "Festivals & events", singular: "festival or event",
    lead: "Festivals and music events that accept artist applications." },
  { id: "other_target", label: "Other industry targets", singular: "industry target",
    lead: "Other music-industry services and organisations." },
];

export function targetCategory(id) {
  return TARGET_CATEGORIES.find((c) => c.id === id) || null;
}

export function categoryLabel(id) {
  return targetCategory(id)?.label || String(id || "industry target").replace(/_/g, " ");
}

// Categories a custom discovery request can ask for (backend-validated).
export const REQUEST_CATEGORIES = [
  ["station", "Radio stations"],
  ["dj", "DJs"],
  ...TARGET_CATEGORIES.map((c) => [c.id, c.label]),
];

export function requestCategoryLabel(id) {
  const hit = REQUEST_CATEGORIES.find(([value]) => value === id);
  return hit ? hit[1] : String(id || "").replace(/_/g, " ");
}
