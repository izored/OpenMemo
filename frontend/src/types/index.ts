export interface Memo {
  id: string;
  type: MemoType;
  title: string;
  description?: string;
  content_text?: string;
  content_raw?: string;
  video_description?: string;
  source_url?: string;
  source_domain?: string;
  source_favicon?: string;
  file_path?: string;
  thumbnail_path?: string;
  /** Multi-image carousel (Instagram sidecar, multi-photo posts). Ordered
   *  slides; thumbnail_path is the first one so the dashboard shows one cover.
   *  Absent/≤1 item = single-media memo. */
  gallery?: GalleryItem[] | null;
  /** How many of this memo's pictures are not on disk yet. Set by the server
   *  when it stripped a remote image URL out of the payload: openMemo renders
   *  only files it owns, so those slots come through empty until the download
   *  lands. Absent means every picture is local. */
  pictures_pending?: number;
  ai_summary?: string;
  // On-demand AI summaries cached per mode (timestamp | insights | essay).
  summaries?: Partial<Record<SummaryMode, string>> | null;
  notes?: string;
  // Transcript state for video/audio memos. The transcript text itself lives in
  // content_text (so it embeds + is searchable); these track UI state, the
  // detected language, and how it was obtained (host captions vs Whisper STT).
  transcript_status?: 'pending' | 'processing' | 'done' | 'error' | null;
  transcript_lang?: string | null;
  transcript_source?: 'captions' | 'stt' | null;
  // Server's verdict on whether content_text is really spoken-word text and not
  // the source's own description. Read it through `transcriptText()`, never by
  // testing transcript_status yourself.
  has_transcript?: boolean;
  // "Make it local" (yt-dlp download) state for link/video memos.
  localize_status?: 'pending' | 'processing' | 'done' | 'error' | null;
  // Last yt-dlp failure reason (truncated) — lets the UI tell an age/login gate
  // ("needs cookies") apart from a region-lock / unsupported source.
  localize_error?: string | null;
  // Audio sub-kind (ADR-005): 'voice' = mic recording (waveform, no aurora),
  // 'music' = uploaded file or linked SoundCloud/Bandcamp/… (cover player +
  // inline card player + aurora). Absent/null for non-audio memos.
  audio_kind?: 'voice' | 'music' | null;
  /** Artist from an uploaded music file's tags (ID3/Vorbis/…), when present. */
  audio_artist?: string | null;
  /** Album name (music only), from the platform's metadata on music-link downloads, or the
   *  source album's name at ingest. */
  audio_album?: string | null;
  sort_order?: number;
  pinned?: boolean;
  /** Liked track (music surfaces: heart on the tile, wide tile, Play liked). */
  liked?: boolean;
  /** Hidden from the main dashboard (still visible in collections); listed in
   *  the passcode-gated hidden section. */
  hidden?: boolean;
  /** Dashboard tile size — 'wide' spans two grid columns. Absent/null = normal. */
  card_size?: 'normal' | 'wide' | null;
  is_processed: boolean;
  created_at: string;
  updated_at: string;
  collections: CollectionRef[];
  tags: string[];
}

export type MemoType = 'note' | 'article' | 'video' | 'image' | 'audio' | 'document' | 'link' | 'code' | 'file';

/** One slide of a carousel memo. `url` is always a still (a photo, or a video
 *  slide's poster) so it renders without a player; `video_url` is present when
 *  the slide is a video: a local `/api/memos/:id/clip/:i` once downloaded, the
 *  source's signed URL until then. The memo page plays it in place. */
export interface GalleryItem {
  url: string;
  type: 'image' | 'video';
  video_url?: string;
}

export type SummaryMode = 'timestamp' | 'insights' | 'essay';

export interface CollectionRef {
  id: string;
  name: string;
  color: string;
}

export interface Collection {
  id: string;
  name: string;
  emoji: string;
  description?: string;
  color: string;
  // Collection sub-kind (ADR-015): 'standard' = normal collection,
  // 'playlist' = music playlist (Music page only). The API defaults to
  // standard, so existing surfaces never see playlists.
  kind?: 'standard' | 'playlist';
  /** Playlists: the source playlist URL they were ingested from. */
  source_url?: string | null;
  pinned: boolean;
  sort_order: number;
  /** Keep this collection's memos out of the All-Memos feed (OPNMMO-0053).
   *  The collection stays in the sidebar, the Collections page and search;
   *  only the dashboard feed drops it. Not a privacy gate - `Memo.hidden` is. */
  hidden_from_dashboard?: boolean;
  created_at: string;
}

/** A music playlist as served by /api/music/playlists (ADR-015). */
export interface MusicPlaylist {
  id: string;
  name: string;
  /** Optional blurb shown under the title — pulled from the source link on
   *  import (where the provider has one) or typed by the user. */
  description?: string | null;
  source_url?: string | null;
  /** What the source was: an album shows a single cover + "Album" label,
   *  a playlist keeps the 4-cover collage. 'hero' = a custom pinned hero card
   *  (image + name, no real tracks) shown only in the Music hero rail. */
  music_kind: 'album' | 'playlist' | 'hero';
  /** Pinned to the Music hero rail (curated top row). */
  pinned?: boolean;
  created_at: string;
  track_count: number;
  /** A hand-set cover image (cache-busted), or null. When present it overrides
   *  the track-art collage everywhere the playlist's art is shown. */
  cover_url?: string | null;
  /** Up to 4 track cover URLs for the collage. */
  covers: string[];
  /** Download progress derived from per-track localize_status. `pending`
   *  counts tracks actively queued/downloading; remote tracks saved without
   *  downloading count in none of done/error/pending/missing. `missing` counts
   *  tracks that claim a local file which is no longer on disk — they look
   *  downloaded in the track list but cannot play. */
  progress: {
    total: number;
    done: number;
    error: number;
    pending: number;
    missing?: number;
    active?: boolean;
  };
}

/** A Space (ADR-020): a Workspace with kind='space'. A separate, hidden area
 *  above collections, isolated by workspace_id but living in the same DB. */
export interface Space {
  id: string;
  name: string;
  emoji?: string | null;
  icon?: string | null;
  color?: string | null;
  description?: string | null;
  /** Notion-style full-bleed cover image URL (cache-busted), or null. */
  cover_url?: string | null;
  /** CSS background-position for the cover focal point (e.g. "50% 30%"), or null = centered. */
  cover_pos?: string | null;
  pinned: boolean;
  sort_order: number;
  created_at: string | null;
  /** Live memo + collection counts (present on list/get). */
  counts?: { memos: number; collections: number };
}

export interface ChatMessage {
  id: string;
  role: 'user' | 'assistant' | 'system';
  content: string;
  sources?: ChatSource[];
  created_at: string;
}

export interface ChatSource {
  memo_id: string;
  title: string;
  domain: string;
  snippet: string;
  distance: number;
}

export interface ChatSession {
  id: string;
  title: string;
  model_used?: string;
  collection_id?: string;
  memo_id?: string;
  created_at: string;
}

export interface OllamaModel {
  name: string;
  model: string;
  size: number;
  digest: string;
  modified_at: string;
}
