import { useRef, useEffect, useState, type SyntheticEvent } from 'react';
import { motion, AnimatePresence } from 'framer-motion';
import { useNavigate, useParams } from 'react-router-dom';
import { CardLink } from '@/components/CardLink';
import { useQuery, useInfiniteQuery, useQueryClient } from '@tanstack/react-query';
import { useDroppable } from '@dnd-kit/core';
import { SortableContext, rectSortingStrategy, useSortable, arrayMove } from '@dnd-kit/sortable';
import { CSS } from '@dnd-kit/utilities';
import { MemoGrid } from '@/components/MemoGrid';
import { PageHeader } from '@/components/PageHeader';
import { BottomBar } from '@/components/BottomBar';
import { IslandFab } from '@/components/IslandFab';
import { MusicAddModal } from '@/components/MusicAddModal';
import { Icon } from '@/components/Icon';
import { musicApi, memoApi, collectionApi } from '@/lib/api';
import { useAudioPlayer, type AudioTrack } from '@/lib/audioPlayer';
import { useAppStore } from '@/stores/appStore';
import { useConfirm } from '@/components/ConfirmModal';
import { useDndBus } from '@/lib/dndBus';
import { cn } from '@/lib/utils';
import type { Memo, MusicPlaylist } from '@/types';

// The Music page (Music Experience V2, OPNMMO-0023 / ADR-015).
//   /music            → hub: playlists row + the full music library grid
//   /music/:playlistId → playlist view: collage hero + numbered track list
// Tracks are plain audio memos (audio_kind=music); playlists are
// playlist-kind collections, invisible everywhere else.

// Sideways rails vs the page's Lenis smooth-scroll. Two failure modes:
// data-lenis-prevent freezes the vertical wheel over a rail (lenis.css sets
// overscroll-behavior: contain, and the rail has no vertical axis to give),
// while WITHOUT the attribute Lenis preventDefaults every wheel event and
// horizontal deltas die. So: no prevent attribute — a vertical wheel over a
// rail page-scrolls smoothly like everywhere else — and a native non-passive
// listener claims clearly-horizontal deltas (trackpad swipe, shift+wheel)
// for the rail before they bubble up to Lenis.
const railBound = new WeakSet<HTMLDivElement>();
function bindRailWheel(el: HTMLDivElement | null) {
  if (!el || railBound.has(el)) return;
  railBound.add(el);
  el.addEventListener(
    'wheel',
    (e) => {
      if (Math.abs(e.deltaX) <= Math.abs(e.deltaY)) return;
      e.preventDefault();
      e.stopPropagation();
      el.scrollLeft += e.deltaX;
    },
    { passive: false },
  );
}

function memoToTrack(m: Memo): AudioTrack {
  return {
    memoId: m.id,
    title: m.title,
    src: `/api/memos/${m.id}/file`,
    subtitle: m.audio_artist || m.source_domain || undefined,
    album: m.audio_album || undefined,
    kind: 'music',
    cover: m.thumbnail_path || null,
    pinned: m.pinned,
    liked: m.liked,
  };
}

/** A track is playable once its file landed (download done or local upload). */
function isReady(m: Memo): boolean {
  return !!m.file_path || m.localize_status === 'done';
}

function PlaylistCover({ covers, size = 'md', kind = 'playlist', override = null, onEdit }: { covers: string[]; size?: 'md' | 'lg'; kind?: 'album' | 'playlist' | 'hero'; override?: string | null; onEdit?: () => void }) {
  // A hand-set cover wins over everything and always renders as a single image.
  // Otherwise: an album (or a custom hero card) is one artwork (single cover);
  // the 4-up collage is reserved for playlists, whose tracks have mixed art.
  const single = !!override || kind === 'album' || kind === 'hero' || covers.length < 4;
  const src = override || covers[0];
  return (
    <div className={cn('om-pl-cover', `om-pl-cover-${size}`, single && 'few', onEdit && 'is-editable')}>
      {!override && covers.length === 0 && (
        <span className="om-pl-cover-glyph"><Icon name="music" size={size === 'lg' ? 28 : 22} /></span>
      )}
      {single && src && (
        <img src={src} alt="" loading="lazy" onError={(e) => ((e.target as HTMLImageElement).style.visibility = 'hidden')} />
      )}
      {!single && covers.length >= 4 &&
        covers.slice(0, 4).map((c, i) => (
          <img key={i} src={c} alt="" loading="lazy" onError={(e) => ((e.target as HTMLImageElement).style.visibility = 'hidden')} />
        ))}
      {onEdit && (
        <button
          type="button"
          className="om-pl-cover-edit"
          onClick={(e) => { e.stopPropagation(); onEdit(); }}
          title="Change cover"
          aria-label="Change cover"
        >
          <Icon name="image" size={size === 'lg' ? 18 : 15} />
          <span>Change cover</span>
        </button>
      )}
    </div>
  );
}

function PlaylistCard({ p, onPlay, isCurrent = false, playing = false }: {
  p: MusicPlaylist; onPlay: () => void; isCurrent?: boolean; playing?: boolean;
}) {
  // Droppable under the same `col-` namespace the sidebar uses, so dragging a
  // track card from the library files it into the playlist — same gesture,
  // same MemoGrid handler, zero new wiring.
  const { isOver, setNodeRef } = useDroppable({ id: `col-${p.id}` });
  // Active downloads only — a playlist saved without downloading is not
  // "stuck at 0%", it's simply remote (meta says how many are local).
  const downloading = p.progress.pending > 0;
  const pct = p.progress.total ? Math.round((p.progress.done / p.progress.total) * 100) : 0;
  const kindLabel = p.music_kind === 'album' ? 'Album' : 'Playlist';
  const meta = downloading
    ? `${p.progress.done} / ${p.progress.total} downloaded · ${kindLabel}`
    : p.progress.done < p.track_count
      ? `${p.track_count} track${p.track_count === 1 ? '' : 's'} · ${p.progress.done} local · ${kindLabel}`
      : `${p.track_count} track${p.track_count === 1 ? '' : 's'} · ${kindLabel}`;
  return (
    <div
      ref={setNodeRef}
      className={cn('om-pl-card', isOver && 'drop-over', isCurrent && 'is-playing')}
    >
      {/* The tile is a real link now, so a playlist opens in a new tab like
          anything else. It replaced a div with role="button", which also means
          the Enter key works for free instead of via a handler. */}
      <CardLink to={`/music/${p.id}`} label={p.name} />
      <div className="om-pl-card-art">
        <PlaylistCover covers={p.covers} kind={p.music_kind} override={p.cover_url} />
        {/* The currently-playing playlist keeps its badge pinned (not hover-only)
            and toggles play/pause; any other card just starts this playlist. */}
        <button
          className="om-pl-card-play"
          onClick={(e) => { e.stopPropagation(); onPlay(); }}
          title={isCurrent ? (playing ? 'Pause' : 'Resume') : 'Play playlist'}
          aria-label={isCurrent ? (playing ? `Pause ${p.name}` : `Resume ${p.name}`) : `Play ${p.name}`}
        >
          <Icon
            name={isCurrent && playing ? 'pause' : 'play'}
            size={16}
            stroke={0}
            style={{ fill: 'currentColor', marginLeft: isCurrent && playing ? 0 : 2 }}
          />
        </button>
      </div>
      <div className="om-pl-card-body">
        {/* Meta rides above the name — eyebrow style, like the page headers. */}
        <span className="om-pl-card-meta mono">
          {meta}
          {p.progress.error > 0 && <span className="om-pl-card-err"> · {p.progress.error} failed</span>}
        </span>
        <span className="om-pl-card-name">{p.name}</span>
        {downloading && (
          <span className="om-pl-card-bar"><span style={{ width: `${pct}%` }} /></span>
        )}
      </div>
    </div>
  );
}

// Full-bleed cover tile for a playlist track (user feedback on 0023): the
// artwork is the whole tile, title rides a bottom gradient, play on hover.
// Remote tracks (saved without downloading) carry an explicit download chip —
// like any music app; downloading/failed states show in the same spot.
function MusicTile({ m, index, active, playing, onPlay, onDownload, onRemove, onDelete, onEditThumb }: {
  m: Memo; index: number; active: boolean; playing: boolean;
  onPlay: () => void; onDownload: () => void; onRemove: () => void; onDelete: () => void;
  onEditThumb: () => void;
}) {
  const ready = isReady(m);
  const failed = m.localize_status === 'error';
  const fetching = m.localize_status === 'pending' || m.localize_status === 'processing';
  const remote = !ready && !failed && !fetching;
  const [confirm, setConfirm] = useState(false);
  const showNotice = useAppStore((s) => s.showNotice);
  const showWhy = (e: SyntheticEvent) => {
    e.stopPropagation();
    showNotice(m.localize_error || 'This track failed to download. Tap the cloud icon to retry.', 'error');
  };
  return (
    <button
      className={cn('om-mtile', active && 'is-active', fetching && 'is-pending', !ready && 'is-offline', m.liked && 'is-liked')}
      onClick={onPlay}
      disabled={fetching}
      title={ready ? `Play ${m.title}` : failed ? 'Download failed — tap the chip to retry' : fetching ? 'Downloading…' : 'Remote track — open it, or tap the chip to download'}
    >
      {m.thumbnail_path ? (
        <img className="om-mtile-img" src={m.thumbnail_path} alt="" loading="lazy"
          onError={(e) => ((e.target as HTMLImageElement).style.visibility = 'hidden')} />
      ) : (
        <span className="om-mtile-glyph"><Icon name="music" size={26} /></span>
      )}
      <span className="om-mtile-num mono">{index + 1}</span>
      <span
        className="om-mtile-pen"
        role="button"
        tabIndex={0}
        title="Edit thumbnail & title"
        aria-label={`Edit thumbnail for ${m.title}`}
        onClick={(e) => { e.stopPropagation(); onEditThumb(); }}
        onKeyDown={(e) => { if (e.key === 'Enter') { e.stopPropagation(); onEditThumb(); } }}
      >
        <Icon name="edit" size={11} />
      </span>
      <span
        className="om-mtile-remove"
        role="button"
        tabIndex={0}
        title="Remove from this playlist"
        aria-label={`Remove ${m.title} from this playlist`}
        onClick={(e) => { e.stopPropagation(); setConfirm(true); }}
        onKeyDown={(e) => { if (e.key === 'Enter') { e.stopPropagation(); setConfirm(true); } }}
      >
        <Icon name="x" size={11} />
      </span>
      {confirm && (
        <div className="om-mtile-confirm" onClick={(e) => { e.stopPropagation(); setConfirm(false); }}>
          <div className="om-mtile-confirm-inner" onClick={(e) => e.stopPropagation()}>
            <button className="om-confirm-btn danger" onClick={(e) => { e.stopPropagation(); onDelete(); setConfirm(false); }}>Delete</button>
            <button className="om-confirm-btn" title="Remove from this playlist. Song stays in your Music library." onClick={(e) => { e.stopPropagation(); onRemove(); setConfirm(false); }}>Remove</button>
            <button className="om-confirm-btn" style={{ opacity: 0.6 }} onClick={(e) => { e.stopPropagation(); setConfirm(false); }}>Cancel</button>
          </div>
        </div>
      )}
      {/* Status label, bottom-corner: names the state in words. The cloud
          badge below is the tap target; this is just the readout. */}
      {failed ? (
        <span
          className="om-mtile-state failed"
          role="button"
          tabIndex={0}
          title={m.localize_error || 'Download failed — tap for details'}
          onClick={showWhy}
          onKeyDown={(e) => { if (e.key === 'Enter') showWhy(e); }}
        >failed · why?</span>
      ) : fetching ? (
        <span className="om-mtile-state"><Icon name="refresh" size={10} className="om-spin" /> downloading</span>
      ) : remote ? (
        <span className="om-mtile-state">not local</span>
      ) : null}
      {ready ? (
        <span className="om-mtile-play" aria-hidden>
          <span className="om-mtile-play-badge">
            <Icon name={active && playing ? 'pause' : 'play'} size={16} stroke={0} style={{ fill: 'currentColor', marginLeft: active && playing ? 0 : 2 }} />
          </span>
        </span>
      ) : fetching ? (
        // Mid-download: the cloud spins, no tap (the pass is already running).
        <span className="om-mtile-cloud is-busy" aria-hidden>
          <span className="om-mtile-cloud-badge"><Icon name="refresh" size={18} className="om-spin" /></span>
        </span>
      ) : (
        // Remote / failed: tap the cloud to pull this track to the device.
        <span
          className={cn('om-mtile-cloud is-action', failed && 'is-failed')}
          role="button"
          tabIndex={0}
          title={failed ? 'Download failed. Tap to retry.' : 'Not on this device. Tap to download.'}
          aria-label={failed ? `Retry download of ${m.title}` : `Download ${m.title}`}
          onClick={(e) => { e.stopPropagation(); onDownload(); }}
          onKeyDown={(e) => { if (e.key === 'Enter') { e.stopPropagation(); onDownload(); } }}
        >
          <span className="om-mtile-cloud-badge"><Icon name="cloudDownload" size={18} /></span>
        </span>
      )}
      <span className="om-mtile-cap">
        {m.liked && (
          <span className="om-mtile-heart" aria-label="Liked" title="Liked">
            <Icon name="heart" size={11} style={{ fill: 'currentColor' }} />
          </span>
        )}
        {m.audio_artist && <span className="om-mtile-artist">{m.audio_artist}</span>}
        <span className="om-mtile-title">{m.title}</span>
      </span>
    </button>
  );
}

// Big hero card (Apple-Music-style top rail): full-bleed art, gradient veil,
// kind eyebrow + name + track count pinned bottom-left, play on hover.
// `layout` + AnimatePresence let a freshly-pinned card slide the row right
// (the prepend animation, OPNMMO music hero). Pinned cards also get hover
// tools: change the background image and unpin/remove from the rail.
function HeroCard({ p, onPlay, isCurrent = false, playing = false, onEditCover, onUnpin }: {
  p: MusicPlaylist; onPlay: () => void; isCurrent?: boolean; playing?: boolean;
  onEditCover?: () => void; onUnpin?: () => void;
}) {
  const isHero = p.music_kind === 'hero';
  const kindLabel = isHero ? 'Pinned' : p.music_kind === 'album' ? 'Album' : 'Playlist';
  // A hand-set cover wins; otherwise a 4-up collage for art-mixed playlists.
  const collage = !p.cover_url && p.music_kind === 'playlist' && p.covers.length >= 4;
  const single = p.cover_url || p.covers[0];
  // Custom hero cards start empty (image-only); only show play once they hold
  // real tracks. Albums/playlists always have a queue to play.
  const canPlay = p.track_count > 0;
  return (
    <motion.div
      layout
      initial={{ opacity: 0, scale: 0.85 }}
      animate={{ opacity: 1, scale: 1 }}
      exit={{ opacity: 0, scale: 0.85 }}
      transition={{ type: 'spring', stiffness: 420, damping: 34 }}
      className={cn('om-hero-card', isCurrent && 'is-playing', isHero && 'is-hero')}
    >
      <CardLink to={`/music/${p.id}`} label={p.name} />
      <div className="om-hero-art">
        {!single ? (
          <span className="om-hero-glyph"><Icon name={isHero ? 'image' : 'music'} size={40} /></span>
        ) : collage ? (
          <PlaylistCover covers={p.covers} kind="playlist" />
        ) : (
          <img src={single} alt="" loading="lazy" onError={(e) => ((e.target as HTMLImageElement).style.visibility = 'hidden')} />
        )}
      </div>
      <div className="om-hero-veil" />
      {(onEditCover || onUnpin) && (
        <div className="om-hero-tools">
          {onEditCover && (
            <button
              className="om-hero-tool"
              onClick={(e) => { e.stopPropagation(); onEditCover(); }}
              title="Change background image"
              aria-label={`Change image for ${p.name}`}
            >
              <Icon name="image" size={14} />
            </button>
          )}
          {onUnpin && (
            <button
              className="om-hero-tool"
              onClick={(e) => { e.stopPropagation(); onUnpin(); }}
              title={isHero ? 'Delete this card' : 'Unpin from hero'}
              aria-label={isHero ? `Delete ${p.name}` : `Unpin ${p.name}`}
            >
              <Icon name={isHero ? 'trash' : 'x'} size={14} />
            </button>
          )}
        </div>
      )}
      <div className="om-hero-cap">
        <span className="om-hero-eyebrow mono">{kindLabel}</span>
        <span className="om-hero-name">{p.name}</span>
        <span className="om-hero-meta">
          {isHero && p.track_count === 0 ? 'Custom card' : `${p.track_count} track${p.track_count === 1 ? '' : 's'}`}
        </span>
      </div>
      {canPlay && (
        <button
          className="om-hero-play"
          onClick={(e) => { e.stopPropagation(); onPlay(); }}
          title={isCurrent ? (playing ? 'Pause' : 'Resume') : `Play ${p.name}`}
          aria-label={isCurrent ? (playing ? `Pause ${p.name}` : `Resume ${p.name}`) : `Play ${p.name}`}
        >
          <Icon
            name={isCurrent && playing ? 'pause' : 'play'}
            size={17}
            stroke={0}
            style={{ fill: 'currentColor', marginLeft: isCurrent && playing ? 0 : 2 }}
          />
        </button>
      )}
    </motion.div>
  );
}

// Dashed "pin something" placeholder that closes the hero rail — same role as
// the New collection / New space tiles. Opens the pin picker.
function HeroAddCard({ onClick }: { onClick: () => void }) {
  return (
    <motion.div
      layout
      data-hero-add
      className="om-hero-card om-hero-add"
      onClick={onClick}
      role="button"
      tabIndex={0}
      onKeyDown={(e) => e.key === 'Enter' && onClick()}
      title="Pin an album, playlist, or a custom card to the hero"
    >
      <Icon name="plus" size={26} />
      <span>Pin to hero</span>
    </motion.div>
  );
}

// Pin picker (OPNMMO music hero): pin an existing album/playlist, or spin up a
// custom image card. Reuses the shared modal shell.
function PinHeroModal({ candidates, onPin, onCreate, onClose }: {
  candidates: MusicPlaylist[];
  onPin: (p: MusicPlaylist) => void;
  onCreate: (name: string) => void;
  onClose: () => void;
}) {
  const [tab, setTab] = useState<'existing' | 'custom'>(candidates.length ? 'existing' : 'custom');
  const [name, setName] = useState('');
  useEffect(() => {
    const h = (e: KeyboardEvent) => { if (e.key === 'Escape') onClose(); };
    window.addEventListener('keydown', h);
    return () => window.removeEventListener('keydown', h);
  }, [onClose]);
  return (
    <>
      <div className="om-backdrop" onClick={onClose} />
      <div className="om-modal" role="dialog" aria-modal="true" aria-label="Pin to hero" style={{ width: 'min(460px, calc(100vw - 32px))' }}>
        <div className="om-modal-head">
          <div style={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
            <span className="mono om-modal-eyebrow">Music hero</span>
            <b style={{ fontSize: 16, fontWeight: 600 }}>Pin to hero</b>
          </div>
          <button className="om-icon-btn" onClick={onClose} aria-label="Close"><Icon name="x" size={14} /></button>
        </div>

        <div className="om-pinhero-tabs">
          <button
            className={cn('om-pinhero-tab', tab === 'existing' && 'active')}
            onClick={() => setTab('existing')}
            disabled={!candidates.length}
          >
            Pin existing
          </button>
          <button
            className={cn('om-pinhero-tab', tab === 'custom' && 'active')}
            onClick={() => setTab('custom')}
          >
            Create card
          </button>
        </div>

        <div className="om-modal-body" style={{ gap: 12 }}>
          {tab === 'existing' ? (
            candidates.length === 0 ? (
              <p className="mono" style={{ margin: 0, fontSize: 12, color: 'var(--text-4)', textAlign: 'center' }}>
                Everything is already pinned. Create a custom card instead.
              </p>
            ) : (
              <div className="om-pinhero-list">
                {candidates.map((p) => {
                  const art = p.cover_url || p.covers[0];
                  return (
                    <button key={p.id} className="om-pinhero-item" onClick={() => onPin(p)} title={`Pin ${p.name}`}>
                      <span className="om-pinhero-art">
                        {art ? (
                          <img src={art} alt="" loading="lazy" onError={(e) => ((e.target as HTMLImageElement).style.visibility = 'hidden')} />
                        ) : (
                          <Icon name="music" size={16} />
                        )}
                      </span>
                      <span className="om-pinhero-meta">
                        <span className="om-pinhero-name">{p.name}</span>
                        <span className="om-pinhero-kind mono">{p.music_kind === 'album' ? 'Album' : 'Playlist'} · {p.track_count} track{p.track_count === 1 ? '' : 's'}</span>
                      </span>
                      <Icon name="pin" size={14} className="om-pinhero-pin" />
                    </button>
                  );
                })}
              </div>
            )
          ) : (
            <>
              <input
                className="om-pl-edit-name"
                value={name}
                autoFocus
                onChange={(e) => setName(e.target.value)}
                onKeyDown={(e) => { if (e.key === 'Enter' && name.trim()) onCreate(name.trim()); }}
                placeholder="Card name (e.g. On Repeat)"
                maxLength={200}
                aria-label="Custom card name"
              />
              <p className="mono" style={{ margin: 0, fontSize: 11, color: 'var(--text-4)' }}>
                You'll pick the background image next.
              </p>
            </>
          )}
        </div>

        {tab === 'custom' && (
          <div className="om-modal-foot">
            <button className="om-btn-ghost" onClick={onClose}>Cancel</button>
            <button className="om-btn-primary" onClick={() => name.trim() && onCreate(name.trim())} disabled={!name.trim()}>
              Create &amp; pin
            </button>
          </div>
        )}
      </div>
    </>
  );
}

// "Favourite Songs" hero — every liked music memo as one tap-to-play queue
// (no server-side liked filter; the click fetches the library and keeps the
// liked ones). Art is a brand gradient + heart, like Apple's starred card.
function HeroLikedCard({ onPlay, onShuffle }: { onPlay: () => void; onShuffle: () => void }) {
  return (
    <motion.div
      layout
      className="om-hero-card om-hero-liked"
      onClick={onPlay}
      role="button"
      tabIndex={0}
      onKeyDown={(e) => e.key === 'Enter' && onPlay()}
      title="Play every liked song"
    >
      <div className="om-hero-art om-hero-liked-art">
        <Icon name="heart" size={56} style={{ fill: 'currentColor' }} />
      </div>
      <div className="om-hero-veil" />
      <div className="om-hero-cap">
        <span className="om-hero-eyebrow mono">Made from your likes</span>
        <span className="om-hero-name">Favourite Songs</span>
        <span className="om-hero-meta">Every song you liked</span>
      </div>
      <button
        className="om-hero-play"
        onClick={(e) => { e.stopPropagation(); onShuffle(); }}
        title="Shuffle liked songs"
        aria-label="Shuffle liked songs"
      >
        <Icon name="shuffle" size={15} />
      </button>
    </motion.div>
  );
}

// Branded library sort dropdown (OPNMMO-0031) — replaces the native <select>
// so the trigger arrow keeps its spacing and the open menu matches the app
// instead of the OS popup. Closes on outside-click or Escape.
const LIB_SORT_OPTS = [
  { v: 'recent', l: 'Recent' },
  { v: 'title', l: 'Title A–Z' },
  { v: 'artist', l: 'Artist A–Z' },
] as const;
type LibSort = (typeof LIB_SORT_OPTS)[number]['v'];

function LibrarySort({ value, onChange }: { value: LibSort; onChange: (v: LibSort) => void }) {
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const onDoc = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') setOpen(false); };
    document.addEventListener('mousedown', onDoc);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onDoc);
      document.removeEventListener('keydown', onKey);
    };
  }, [open]);
  const current = LIB_SORT_OPTS.find((o) => o.v === value) ?? LIB_SORT_OPTS[0];
  return (
    <div className="om-lib-sort" ref={ref}>
      <button
        type="button"
        className="om-lib-sort-btn mono"
        onClick={() => setOpen((v) => !v)}
        aria-haspopup="listbox"
        aria-expanded={open}
        title="Sort the library"
      >
        <span>{current.l}</span>
        <Icon name="chevronDown" size={12} className={cn('om-lib-sort-caret', open && 'open')} />
      </button>
      {open && (
        <div className="om-lib-sort-menu" role="listbox" aria-label="Sort the library">
          {LIB_SORT_OPTS.map((o) => (
            <button
              key={o.v}
              type="button"
              role="option"
              aria-selected={o.v === value}
              className={cn('om-lib-sort-opt mono', o.v === value && 'active')}
              onClick={() => { onChange(o.v); setOpen(false); }}
            >
              <span>{o.l}</span>
              {o.v === value && <Icon name="check" size={13} />}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

// Sortable wrapper for a playlist tile — same app-level DndContext the cards
// use (distance: 8 keeps clicks working; see CLAUDE.md).
function SortableTile({ id, children }: { id: string; children: React.ReactNode }) {
  const { attributes, listeners, setNodeRef, transform, transition, isDragging } = useSortable({ id });
  return (
    <div
      ref={setNodeRef}
      {...attributes}
      {...(listeners || {})}
      style={{ transform: CSS.Transform.toString(transform), transition, opacity: isDragging ? 0.4 : 1 }}
    >
      {children}
    </div>
  );
}

export function MusicPage() {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { playlistId } = useParams();
  const setMusicModalOpen = useAppStore((s) => s.setMusicModalOpen);
  const musicModalOpen = useAppStore((s) => s.musicModalOpen);
  const openThumbEdit = useAppStore((s) => s.openThumbEdit);
  const openCoverEdit = useAppStore((s) => s.openCoverEdit);
  const [ask, confirmModal] = useConfirm();
  const showNotice = useAppStore((s) => s.showNotice);
  const { playQueue, toggle, isActive, playing, queueSource } = useAudioPlayer();
  // True when the live queue was started from this playlist/album card.
  const isPlayingSource = (id: string) => queueSource?.kind === 'playlist' && queueSource.id === id;
  // Tapping a card's badge: toggle if it's already the live source, else start it.
  const playOrToggle = (p: MusicPlaylist) => (isPlayingSource(p.id) ? toggle() : playPlaylist(p));

  const { data: playlists = [] } = useQuery({
    queryKey: ['music-playlists'],
    queryFn: musicApi.playlists,
    // Live progress while any playlist is still downloading; idle otherwise.
    refetchInterval: (q) => {
      const d = q.state.data as MusicPlaylist[] | undefined;
      return d?.some((p) => p.progress.pending > 0) ? 2500 : false;
    },
  });
  const anyDownloading = playlists.some((p) => p.progress.pending > 0);

  // Library search + sort. Search debounces (no request per keystroke) and
  // both feed the server: `search` is the same title/content filter the list
  // API already had, `sort` is the new recent/title/artist order.
  const [libSearch, setLibSearch] = useState('');
  const [libQuery, setLibQuery] = useState('');
  const [libSort, setLibSort] = useState<'recent' | 'title' | 'artist'>('recent');
  useEffect(() => {
    const t = setTimeout(() => setLibQuery(libSearch.trim()), 300);
    return () => clearTimeout(t);
  }, [libSearch]);

  // The library: standalone music memos only (same infinite pattern as the
  // dashboard). Playlist tracks are excluded server-side and live inside
  // their playlist view. Polls along with playlist progress so a deleted
  // playlist's freed tracks pop in.
  const {
    data: libData,
    isLoading: libLoading,
    fetchNextPage,
    hasNextPage,
    isFetchingNextPage,
  } = useInfiniteQuery({
    queryKey: ['memos', 'music-library', libQuery, libSort],
    queryFn: ({ pageParam }) =>
      memoApi.list({
        type: 'audio',
        audio_kind: 'music',
        search: libQuery || undefined,
        sort: libSort,
        offset: pageParam,
      }),
    initialPageParam: 0,
    getNextPageParam: (lastPage) => {
      const next = lastPage.offset + lastPage.limit;
      return next < lastPage.total ? next : undefined;
    },
    refetchInterval: anyDownloading ? 4000 : false,
    staleTime: 60 * 1000,
  });
  const library: Memo[] = libData?.pages.flatMap((p) => p.items) ?? [];

  const sentinelRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const el = sentinelRef.current;
    if (!el) return;
    const observer = new IntersectionObserver(
      ([entry]) => {
        if (entry.isIntersecting && hasNextPage && !isFetchingNextPage) fetchNextPage();
      },
      { rootMargin: '300px' },
    );
    observer.observe(el);
    return () => observer.disconnect();
  }, [hasNextPage, isFetchingNextPage, fetchNextPage]);

  // Tracks of the open playlist (playlist order = recency stagger, see ingest).
  const { data: plTracks, isLoading: tracksLoading } = useQuery({
    queryKey: ['memos', 'playlist-tracks', playlistId],
    // audio_kind, not type: a still-remote or failed track is type='link'
    // (type only flips to 'audio' once the file lands), so filtering by type
    // would hide every track that isn't local yet. Music kind catches them all.
    queryFn: () =>
      memoApi.list({ audio_kind: 'music', collection_id: playlistId!, limit: 200 }),
    enabled: !!playlistId,
    refetchInterval: anyDownloading ? 2500 : false,
  });
  const tracks: Memo[] = plTracks?.items ?? [];

  // Drag-to-reorder (playlist view). Local order mirrors the server list,
  // diverges while a drag is live, and persists on drop by rewriting the
  // recency stagger — the exact trick the dashboard grid uses.
  const dndBus = useDndBus();
  const [orderedTracks, setOrderedTracks] = useState<Memo[]>([]);
  const orderRef = useRef<Memo[]>([]);
  const draggingRef = useRef(false);
  // Server list wins whenever no drag is live (same guard MemoGrid uses).
  useEffect(() => {
    if (draggingRef.current) return;
    const list: Memo[] = plTracks?.items ?? [];
    setOrderedTracks(list);
    orderRef.current = list;
  }, [plTracks]);

  // eslint-disable-next-line react-hooks/immutability -- effect intentionally writes the shared handler-bus ref each render to keep handlers fresh (CLAUDE.md dnd bus)
  useEffect(() => {
    if (!dndBus || !playlistId) return;
    // eslint-disable-next-line react-hooks/immutability -- intentional cross-component handler bus shared via a ref (see CLAUDE.md dnd bus)
    dndBus.current = {
      onDragStart: () => {
        draggingRef.current = true;
      },
      onDragOver: (event) => {
        const { active, over } = event;
        if (!over || active.id === over.id) return;
        const oldIndex = orderRef.current.findIndex((m) => m.id === active.id);
        const newIndex = orderRef.current.findIndex((m) => m.id === over.id);
        if (oldIndex === -1 || newIndex === -1) return;
        orderRef.current = arrayMove(orderRef.current, oldIndex, newIndex);
        setOrderedTracks([...orderRef.current]);
      },
      onDragEnd: () => {
        const final = orderRef.current;
        if (!final.length) {
          draggingRef.current = false;
          return;
        }
        // Top track gets NOW, each next 1s earlier — dragged order persists,
        // and a memo added later still lands on top of the playlist.
        const base = Date.now();
        Promise.all(
          final.map((m, i) => memoApi.setRecency(m.id, new Date(base - i * 1000).toISOString())),
        )
          .catch(() => { /* refetch below restores the server truth */ })
          .finally(() => {
            draggingRef.current = false;
            queryClient.invalidateQueries({ queryKey: ['memos'] });
          });
      },
    };
    return () => {
      if (dndBus) dndBus.current = {};
    };
  });

  const queueFrom = (all: Memo[], startMemo?: Memo, opts?: { shuffle?: boolean; sourcePlaylistId?: string }) => {
    const ready = all.filter(isReady);
    if (!ready.length) return;
    const start = startMemo ? ready.findIndex((m) => m.id === startMemo.id) : 0;
    // Stamp the queue with its playlist (the open one, or the card that was
    // played) so the player's cover art links back to it.
    const plId = opts?.sourcePlaylistId ?? playlistId;
    playQueue(ready.map(memoToTrack), Math.max(0, start), {
      shuffle: opts?.shuffle,
      source: plId ? { kind: 'playlist', id: plId } : null,
    });
  };

  const playPlaylist = async (p: MusicPlaylist, opts?: { shuffle?: boolean }) => {
    const res = await queryClient.fetchQuery({
      queryKey: ['memos', 'playlist-tracks', p.id],
      queryFn: () => memoApi.list({ audio_kind: 'music', collection_id: p.id, limit: 200 }),
      staleTime: 10 * 1000,
    });
    queueFrom(res.items as Memo[], undefined, { ...opts, sourcePlaylistId: p.id });
  };

  // Play the library as a queue — what you see is what queues (current
  // search + sort), fetched fresh up to the same 200-track cap playlists use.
  const playLibrary = async (opts?: { shuffle?: boolean }) => {
    const res = await queryClient.fetchQuery({
      queryKey: ['memos', 'music-library-queue', libQuery, libSort],
      queryFn: () =>
        memoApi.list({
          type: 'audio',
          audio_kind: 'music',
          search: libQuery || undefined,
          sort: libSort,
          limit: 200,
        }),
      staleTime: 10 * 1000,
    });
    queueFrom(res.items as Memo[], undefined, opts);
  };

  // Liked queue — server-side liked filter (OPNMMO-0041) so songs liked from
  // INSIDE a playlist still reach Favourite Songs (the library list excludes
  // playlist-born tracks; liked=true bypasses that). Same 200-track cap.
  const playLiked = async (opts?: { shuffle?: boolean }) => {
    const res = await queryClient.fetchQuery({
      queryKey: ['memos', 'music-liked-queue'],
      queryFn: () => memoApi.list({ type: 'audio', audio_kind: 'music', liked: true, limit: 200 }),
      staleTime: 10 * 1000,
    });
    queueFrom(res.items as Memo[], undefined, opts);
  };

  const deleteMemo = async (m: Memo) => {
    try {
      await memoApi.delete(m.id);
    } catch { /* errors surface via query refetch */ }
    queryClient.invalidateQueries({ queryKey: ['memos'] });
    queryClient.invalidateQueries({ queryKey: ['music-playlists'] });
  };

  // Pull a track out of the open playlist. The memo survives — playlist-born
  // tracks resurface in the library, dragged-in ones never left it.
  const removeFromPlaylist = async (m: Memo) => {
    if (!playlistId) return;
    try {
      await collectionApi.removeMemo(playlistId, m.id);
    } catch { /* surfaced by the queries refetching */ }
    queryClient.invalidateQueries({ queryKey: ['memos'] });
    queryClient.invalidateQueries({ queryKey: ['music-playlists'] });
  };

  // Per-track "download locally" — same Make-it-local pipeline, one track.
  const downloadTrack = async (m: Memo) => {
    try {
      await memoApi.localize(m.id, 'audio');
    } catch { /* surfaced by polling */ }
    queryClient.invalidateQueries({ queryKey: ['memos', 'playlist-tracks'] });
    queryClient.invalidateQueries({ queryKey: ['music-playlists'] });
  };

  // Returns how many tracks were queued, or null if the call itself failed.
  const downloadAll = async (p: MusicPlaylist, scope: 'missing' | 'all' = 'missing') => {
    let queued: number | null = null;
    try {
      queued = (await musicApi.downloadPlaylist(p.id, scope)).queued;
    } catch { /* surfaced by polling */ }
    queryClient.invalidateQueries({ queryKey: ['memos', 'playlist-tracks'] });
    queryClient.invalidateQueries({ queryKey: ['music-playlists'] });
    return queued;
  };

  // Pull the whole thing down again, on-disk tracks included. The escape hatch
  // for a library whose files went missing in a way the per-track state can't
  // see (bad rip, half-written files, a restore that brought back the wrong
  // ones). Confirmed because it re-downloads every track, not just the gaps.
  const redownloadEverything = async (p: MusicPlaylist) => {
    const ok = await ask({
      title: `Re-download all ${p.track_count} track${p.track_count === 1 ? '' : 's'}?`,
      body: `Every track in "${p.name}" is pulled from its source again, including the ones already on this device. Each keeps playing off its current file until the new one lands.`,
      confirmLabel: 'Re-download',
    });
    if (!ok) return;
    const queued = await downloadAll(p, 'all');
    if (queued === null) return; // request failed; the polling refetch surfaces it
    // A playlist of uploads has nothing to re-fetch (no source to fetch from).
    // Silence would read as a dead button, so say it.
    if (queued === 0) {
      showNotice('Nothing to re-download. These tracks have no source link to fetch from.', 'error');
    } else {
      showNotice(`Re-downloading ${queued} track${queued > 1 ? 's' : ''}.`);
    }
  };

  // Pause a running bulk pass. The in-flight track finishes; the rest reset to
  // remote and the Download all button comes back to resume.
  const pauseDownload = async (p: MusicPlaylist) => {
    try {
      await musicApi.pausePlaylistDownload(p.id);
    } catch { /* surfaced by polling */ }
    queryClient.invalidateQueries({ queryKey: ['memos', 'playlist-tracks'] });
    queryClient.invalidateQueries({ queryKey: ['music-playlists'] });
  };

  // Create an empty playlist right on the page — no URL, no memo needed.
  const [creatingPl, setCreatingPl] = useState(false);
  const [newPlName, setNewPlName] = useState('');
  const createPlaylist = async () => {
    const name = newPlName.trim();
    if (!name) return;
    try {
      const created = await collectionApi.create({ name, kind: 'playlist' });
      setNewPlName('');
      setCreatingPl(false);
      queryClient.invalidateQueries({ queryKey: ['music-playlists'] });
      navigate(`/music/${created.id}`);
    } catch { /* keep the input so the name survives a retry */ }
  };

  // ── Music hero rail pinning (OPNMMO) ──
  // The top rail is curated: Favourite Songs (always first), then items the
  // user pinned, then newest albums/playlists fill the rest so it's never bare.
  const [pinModalOpen, setPinModalOpen] = useState(false);
  // The hero CTA next to "Add music" only shows once the rail scrolls away.
  const [heroVisible, setHeroVisible] = useState(true);
  const heroSectionRef = useRef<HTMLElement>(null);
  useEffect(() => {
    const el = heroSectionRef.current;
    if (!el) return;
    const io = new IntersectionObserver(([e]) => setHeroVisible(e.isIntersecting), { rootMargin: '-72px 0px 0px 0px' });
    io.observe(el);
    return () => io.disconnect();
  }, []);

  // The dashed "Pin to hero" placeholder only earns a spot at the end of the
  // rail when it can sit fully inside the viewport. Once the real cards fill the
  // rail's width, the placeholder would push past the right edge (forcing the
  // rail to overflow), so we drop it and surface the header CTA instead. We
  // measure the rail's real content against its visible width with a
  // ResizeObserver (cards/viewport changes) + window resize, rAF-debounced.
  const heroRowRef = useRef<HTMLDivElement>(null);
  const [heroAddFits, setHeroAddFits] = useState(true);
  // Number of real hero cards actually rendered (Favourite Songs + pinned, then
  // newest fill up to the rail cap). A primitive so the measure effect re-runs
  // on pin/unpin/fill — derived here, ahead of the hub-only `heroCards` which is
  // declared after the playlist-view early return. Cap mirrors HERO_MAX (6).
  const heroPinnedCount = playlists.filter((p) => p.pinned).length;
  const heroFillCount = Math.min(
    Math.max(0, 6 - heroPinnedCount),
    playlists.filter((p) => !p.pinned && p.music_kind !== 'hero').length,
  );
  const heroCardCount = 1 + heroPinnedCount + heroFillCount;
  useEffect(() => {
    const el = heroRowRef.current;
    if (!el) return;
    let raf = 0;
    const measure = () => {
      raf = 0;
      // Reserve the placeholder's footprint: 200px tile (150px on a phone) plus
      // the rail's 16px gap — matches .om-hero-add in openmemo.css.
      const addW = 16 + (window.innerWidth <= 640 ? 150 : 200);
      // Intrinsic width of the rail's real content (scrollWidth is scroll-
      // position independent, and folds in the rail's own side padding). The
      // placeholder, when currently rendered, contributes addW to scrollWidth —
      // subtract it so the fits-check can't oscillate with its own output.
      const addPresent = !!el.querySelector('[data-hero-add]');
      const realWidth = el.scrollWidth - (addPresent ? addW : 0);
      // It fits only if adding it back stays inside the rail's visible width.
      setHeroAddFits(realWidth + addW <= el.clientWidth);
    };
    const schedule = () => { if (!raf) raf = requestAnimationFrame(measure); };
    const ro = new ResizeObserver(schedule);
    ro.observe(el);
    window.addEventListener('resize', schedule);
    schedule();
    return () => { ro.disconnect(); window.removeEventListener('resize', schedule); if (raf) cancelAnimationFrame(raf); };
    // Re-measure when the card set changes (pin/unpin/fill) so the placeholder
    // appears or yields as the rail's real width shifts. `library.length` is in
    // here so the observer (re)attaches when the rail first mounts on a page
    // that has a library but no playlists yet (showHero flips true).
  }, [heroCardCount, library.length]);

  // Pin an existing album/playlist to the hero (repurposed Collection.pinned).
  const pinToHero = async (p: MusicPlaylist) => {
    setPinModalOpen(false);
    try {
      await collectionApi.update(p.id, { pinned: true });
    } catch { /* surfaced by refetch */ }
    queryClient.invalidateQueries({ queryKey: ['music-playlists'] });
  };

  // Unpin: an existing album/playlist just leaves the rail (stays in its
  // library row); a custom 'hero' card has nowhere else to live, so remove it.
  const unpinFromHero = async (p: MusicPlaylist) => {
    try {
      if (p.music_kind === 'hero') {
        if (!(await ask({
          title: 'Delete this pinned card?',
          body: `"${p.name}" goes from the Music page. The tracks themselves stay in your library.`,
          confirmLabel: 'Delete',
          danger: true,
        }))) return;
        await collectionApi.delete(p.id);
      } else {
        await collectionApi.update(p.id, { pinned: false });
      }
    } catch { /* surfaced by refetch */ }
    queryClient.invalidateQueries({ queryKey: ['music-playlists'] });
  };

  // Create a custom hero card — an empty pinned playlist tagged music_kind
  // 'hero'. Right after, open the cover editor so the user sets its image (3.2).
  const createHeroCard = async (name: string) => {
    setPinModalOpen(false);
    try {
      const created = await collectionApi.create({ name, kind: 'playlist', music_kind: 'hero', pinned: true });
      queryClient.invalidateQueries({ queryKey: ['music-playlists'] });
      openCoverEdit({
        id: created.id, name, music_kind: 'hero', pinned: true,
        cover_url: null, covers: [], track_count: 0,
        created_at: new Date().toISOString(),
        progress: { total: 0, done: 0, error: 0, pending: 0 },
      });
    } catch { /* surfaced by refetch */ }
  };

  // Edit a playlist's name + description, inline in the hero. Description seeds
  // from the source link on import; the user can rewrite it here either way.
  const [editingPl, setEditingPl] = useState(false);
  const [editName, setEditName] = useState('');
  const [editDesc, setEditDesc] = useState('');
  const startEditPlaylist = (p: MusicPlaylist) => {
    setEditName(p.name);
    setEditDesc(p.description ?? '');
    setEditingPl(true);
  };
  const savePlaylistMeta = async (p: MusicPlaylist) => {
    const name = editName.trim();
    if (!name) return;
    try {
      await collectionApi.update(p.id, { name, description: editDesc.trim() || null });
    } catch { /* surfaced by refetch */ }
    setEditingPl(false);
    queryClient.invalidateQueries({ queryKey: ['music-playlists'] });
  };

  const deletePlaylist = async (p: MusicPlaylist) => {
    const ok = await ask({
      title: `Delete "${p.name}"?`,
      body: `Its ${p.track_count} track${p.track_count === 1 ? '' : 's'} move back to your music library. Only the playlist goes.`,
      confirmLabel: 'Delete playlist',
      danger: true,
    });
    if (!ok) return;
    await collectionApi.delete(p.id);
    queryClient.invalidateQueries({ queryKey: ['music-playlists'] });
    queryClient.invalidateQueries({ queryKey: ['memos'] });
    navigate('/music');
  };

  // ── Playlist view (/music/:playlistId) ──
  if (playlistId) {
    const playlist = playlists.find((p) => p.id === playlistId);
    const trackTotal = playlist?.track_count ?? tracks.length;
    const downloading = (playlist?.progress.pending ?? 0) > 0;
    // A bulk "Download all" pass is in flight (the backend says so). Only this
    // swaps the header to a Pause button. A single tile's download goes pending
    // too, but it is not a bulk pass, so the header keeps Download all.
    const bulkActive = !!playlist?.progress.active;
    // Tracks not on this device (remote, queued, or failed). Any of them can be
    // (re)pulled, so the playlist keeps its re-download control.
    const notLocal = tracks.filter((t) => !isReady(t));
    // Tracks that look local but whose file is gone from disk. Only the backend
    // can tell (it stats the files), so this count comes off the playlist, not
    // off the track rows — those still carry a file_path and read as ready.
    const missingCount = playlist?.progress.missing ?? 0;
    const offDevice = notLocal.length + missingCount;
    const failedTracks = notLocal.filter((t) => t.localize_status === 'error');
    const failedCount = failedTracks.length;
    // The most common failure reason across failed tracks — surfaced as the
    // playlist-level "why?" so the user sees the overall cause in one tap.
    const failReason = (() => {
      const counts = new Map<string, number>();
      for (const t of failedTracks) {
        if (t.localize_error) counts.set(t.localize_error, (counts.get(t.localize_error) ?? 0) + 1);
      }
      const top = [...counts.entries()].sort((a, b) => b[1] - a[1])[0];
      return top ? top[0] : null;
    })();
    // The bulk control stays put whenever any track is still off-device. A
    // single-track download (one tile's cloud chip) must NOT steal the header
    // button. Only that one tile shows its own spinner. So no processing gate.
    const canRedownload = offDevice > 0;
    return (
      <div className="om-music">
        <button className="om-music-back" onClick={() => navigate('/music')} title="Back to Music">
          <Icon name="chevronLeft" size={14} />
          <span>Back to Music</span>
        </button>

        <header className="om-pl-hero">
          <PlaylistCover
            covers={playlist?.covers ?? tracks.filter((t) => t.thumbnail_path).slice(0, 4).map((t) => t.thumbnail_path!)}
            size="lg"
            kind={playlist?.music_kind}
            override={playlist?.cover_url}
            onEdit={playlist ? () => openCoverEdit(playlist) : undefined}
          />
          <div className="om-pl-hero-body">
            <span className="om-greet-eyebrow mono">
              {playlist?.music_kind === 'album' ? 'Album' : 'Playlist'} · {trackTotal} track{trackTotal === 1 ? '' : 's'}
              {downloading && playlist && ` · ${playlist.progress.done}/${playlist.progress.total} downloaded`}
            </span>
            {editingPl && playlist ? (
              <div className="om-pl-edit">
                <input
                  className="om-pl-edit-name"
                  value={editName}
                  onChange={(e) => setEditName(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') savePlaylistMeta(playlist);
                    if (e.key === 'Escape') setEditingPl(false);
                  }}
                  placeholder="Playlist name"
                  maxLength={200}
                  autoFocus
                  aria-label="Playlist name"
                />
                <textarea
                  className="om-pl-edit-desc"
                  value={editDesc}
                  onChange={(e) => setEditDesc(e.target.value)}
                  placeholder="Add a description (pulled from the link on import, or write your own)"
                  maxLength={1000}
                  rows={3}
                  aria-label="Playlist description"
                />
                <div className="om-pl-edit-actions">
                  <button className="om-btn-primary" onClick={() => savePlaylistMeta(playlist)} disabled={!editName.trim()}>
                    <Icon name="check" size={13} />
                    <span>Save</span>
                  </button>
                  <button className="om-btn-secondary" onClick={() => setEditingPl(false)}>Cancel</button>
                </div>
              </div>
            ) : (
              <>
                <div className="om-pl-title-row">
                  <h1 className="om-greet-title">{playlist?.name ?? 'Playlist'}</h1>
                  {playlist && (
                    <button
                      className="om-pl-edit-btn"
                      onClick={() => startEditPlaylist(playlist)}
                      title="Edit name & description"
                      aria-label="Edit playlist"
                    >
                      <Icon name="edit" size={14} />
                    </button>
                  )}
                </div>
                {playlist?.description && <p className="om-pl-hero-desc">{playlist.description}</p>}
              </>
            )}
            <div className="om-pl-hero-actions">
              <button
                className="om-btn-primary om-pl-playall"
                onClick={() => queueFrom(orderedTracks)}
                disabled={!tracks.some(isReady)}
              >
                <Icon name="play" size={13} stroke={0} style={{ fill: 'currentColor' }} />
                <span>Play all</span>
              </button>
              <button
                className="om-btn-secondary"
                onClick={() => queueFrom(orderedTracks, undefined, { shuffle: true })}
                disabled={!tracks.some(isReady)}
                title="Play this playlist in random order"
              >
                <Icon name="shuffle" size={13} />
                <span>Shuffle</span>
              </button>
              {orderedTracks.some((m) => m.liked && isReady(m)) && (
                <button
                  className="om-btn-secondary"
                  onClick={() => queueFrom(orderedTracks.filter((m) => m.liked))}
                  title="Play only the liked tracks"
                >
                  <Icon name="heart" size={13} />
                  <span>Play liked</span>
                </button>
              )}
              {playlist && bulkActive ? (
                <button
                  className="om-btn-secondary"
                  onClick={() => pauseDownload(playlist)}
                  title="Pause the download. The current track finishes; the rest stop and can be resumed."
                >
                  <Icon name="pause" size={13} stroke={0} style={{ fill: 'currentColor' }} />
                  <span>Pause download</span>
                </button>
              ) : playlist && canRedownload ? (
                <button
                  className="om-btn-secondary"
                  onClick={() => downloadAll(playlist)}
                  title={missingCount > 0
                    ? `${missingCount} track(s) lost their file. Pull every track that is not on this device back down.`
                    : failedCount > 0
                      ? 'Retry every track that is not on this device yet'
                      : 'Download every remote track to this device'}
                >
                  <Icon name="cloudDownload" size={13} />
                  <span>
                    {failedCount > 0 || missingCount > 0
                      ? `Re-download (${offDevice})`
                      : 'Download all'}
                  </span>
                </button>
              ) : null}
              {playlist && !bulkActive && trackTotal > 0 && (
                <button
                  className="om-btn-secondary"
                  onClick={() => redownloadEverything(playlist)}
                  title="Pull every track from its source again, including the ones already on this device"
                >
                  <Icon name="refresh" size={13} />
                  <span>Re-download all</span>
                </button>
              )}
              {failedCount > 0 && failReason && (
                <button
                  className="om-btn-secondary"
                  onClick={() => showNotice(`${failedCount} track${failedCount > 1 ? 's' : ''} failed: ${failReason}`, 'error')}
                  title="Why did tracks fail to download?"
                >
                  <span>Why?</span>
                </button>
              )}
              {playlist?.source_url && (
                <a className="om-btn-secondary" href={playlist.source_url} target="_blank" rel="noreferrer" title="Open the source playlist">
                  <Icon name="arrowUpRight" size={13} />
                  <span>Source</span>
                </a>
              )}
              {playlist && (
                <button className="om-btn-secondary om-pl-delete" onClick={() => deletePlaylist(playlist)} title="Delete playlist (tracks stay)">
                  <Icon name="trash" size={13} />
                </button>
              )}
            </div>
          </div>
        </header>

        {/* Which playlist the tiles below belong to — spelled out, no guessing. */}
        <div className="om-section-head" style={{ marginBottom: 12 }}>
          <span className="om-section-label mono">Tracks in “{playlist?.name ?? 'this playlist'}”</span>
          <Icon name="listMusic" size={11} className="om-section-icon" />
        </div>

        {tracksLoading ? (
          <div className="om-empty"><div className="om-empty-mark"><Icon name="refresh" size={24} /></div><p>Loading tracks…</p></div>
        ) : tracks.length === 0 ? (
          <div className="om-empty">
            <div className="om-empty-mark"><Icon name="music" size={24} /></div>
            <p>No tracks in this playlist yet. Drag a song from the library onto its card.</p>
          </div>
        ) : (
          <SortableContext items={orderedTracks.map((m) => m.id)} strategy={rectSortingStrategy}>
            <div className="om-track-grid">
              {orderedTracks.map((m, i) => (
                <SortableTile key={m.id} id={m.id}>
                  <MusicTile
                    m={m}
                    index={i}
                    active={isActive(m.id)}
                    playing={isActive(m.id) && playing}
                    onPlay={() => {
                      if (isActive(m.id)) toggle();
                      else if (isReady(m)) queueFrom(orderedTracks, m);
                      // Remote / failed → open the memo (embed, Make-it-local, error
                      // detail). Downloads stay behind the explicit chip.
                      else navigate(`/memo/${m.id}`);
                    }}
                    onDownload={() => downloadTrack(m)}
                    onRemove={() => removeFromPlaylist(m)}
                    onDelete={() => deleteMemo(m)}
                    onEditThumb={() => openThumbEdit(m)}
                  />
                </SortableTile>
              ))}
            </div>
          </SortableContext>
        )}
      </div>
    );
  }

  // ── Hub view (/music) ──
  // Apple-Music-style hub: hero rail (Favourite Songs + newest saves), then
  // an Albums rail, a Playlists rail, and the full library grid below. Every
  // rail scrolls sideways.
  const albums = playlists.filter((p) => p.music_kind === 'album');
  const plOnly = playlists.filter((p) => p.music_kind === 'playlist');
  // Hero rail = pinned items first (backend orders pinned→newest), then newest
  // albums/playlists fill the rest so the rail is never bare. Custom 'hero'
  // cards only ever live here. Favourite Songs is prepended separately.
  const HERO_MAX = 6;
  const pinnedHero = playlists.filter((p) => p.pinned);
  const heroFillPool = playlists.filter((p) => !p.pinned && p.music_kind !== 'hero');
  const heroFill = heroFillPool.slice(0, Math.max(0, HERO_MAX - pinnedHero.length));
  const heroCards = [...pinnedHero, ...heroFill];
  // Candidates the pin picker can add (not already pinned, real album/playlist).
  const pinCandidates = playlists.filter((p) => !p.pinned && p.music_kind !== 'hero');
  const showHero = playlists.length > 0 || library.length > 0;
  return (
    <div className="om-bbar-page">
    {confirmModal}
    <div className="om-music">
      {/* Same header as every page; the Music page's own add-modal (music links,
          uploads, playlists) opens from this action and the bottom-bar island. */}
      <PageHeader eyebrow="Music library" title="Music" sub="Every song you saved, ready to play.">
        {/* The hero pin shortcut surfaces when the dashed placeholder can't —
            either the rail scrolled out of view, or it ran out of horizontal
            room for the placeholder to sit on screen (heroAddFits is false). */}
        <AnimatePresence>
          {showHero && (!heroVisible || !heroAddFits) && (
            <motion.button
              key="hero-cta"
              initial={{ opacity: 0, scale: 0.9, width: 0 }}
              animate={{ opacity: 1, scale: 1, width: 'auto' }}
              exit={{ opacity: 0, scale: 0.9, width: 0 }}
              transition={{ duration: 0.18 }}
              className="om-btn-secondary om-hero-cta"
              onClick={() => setPinModalOpen(true)}
              title="Pin an album, playlist, or a custom card to the hero"
            >
              <Icon name="pin" size={13} />
              <span>Pin to hero</span>
            </motion.button>
          )}
        </AnimatePresence>
        <button className="om-btn-primary" onClick={() => setMusicModalOpen(true)} title="Add music">
          <Icon name="plus" size={13} />
          <span>Add music</span>
        </button>
      </PageHeader>

      {showHero && (
        <section className="om-music-sect" ref={heroSectionRef}>
          <div
            className="om-hero-row"
            ref={(el) => { bindRailWheel(el); heroRowRef.current = el; }}
          >
            <HeroLikedCard onPlay={() => playLiked()} onShuffle={() => playLiked({ shuffle: true })} />
            <AnimatePresence mode="popLayout" initial={false}>
              {heroCards.map((p) => (
                <HeroCard
                  key={p.id}
                  p={p}
                  onPlay={() => playOrToggle(p)}
                  isCurrent={isPlayingSource(p.id)}
                  playing={playing}
                  onEditCover={p.pinned ? () => openCoverEdit(p) : undefined}
                  onUnpin={p.pinned ? () => unpinFromHero(p) : undefined}
                />
              ))}
            </AnimatePresence>
            {/* Only render the dashed placeholder when it fits fully on screen;
                otherwise the header "Pin to hero" CTA takes over (see effect). */}
            {heroAddFits && <HeroAddCard onClick={() => setPinModalOpen(true)} />}
          </div>
        </section>
      )}

      {albums.length > 0 && (
        <section className="om-music-sect">
          <div className="om-section-head">
            <span className="om-section-label mono">Albums</span>
            <Icon name="music" size={11} className="om-section-icon" />
          </div>
          <div className="om-pl-row" ref={bindRailWheel}>
            {albums.map((p) => (
              <PlaylistCard
                key={p.id}
                p={p}
                onPlay={() => playOrToggle(p)}
                isCurrent={isPlayingSource(p.id)}
                playing={playing}
              />
            ))}
          </div>
        </section>
      )}

      <section className="om-music-sect">
        <div className="om-section-head">
          <span className="om-section-label mono">Playlists</span>
          <span className="om-lib-actions">
            {creatingPl ? (
              <span className="om-lib-search">
                <Icon name="listMusic" size={11} />
                <input
                  autoFocus
                  value={newPlName}
                  onChange={(e) => setNewPlName(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') createPlaylist();
                    if (e.key === 'Escape') { setCreatingPl(false); setNewPlName(''); }
                  }}
                  placeholder="Playlist name"
                  maxLength={200}
                  aria-label="New playlist name"
                />
                <button className="om-lib-search-x" onClick={createPlaylist} disabled={!newPlName.trim()} title="Create playlist" aria-label="Create playlist">
                  <Icon name="check" size={10} />
                </button>
              </span>
            ) : (
              <button className="om-lib-act" onClick={() => setCreatingPl(true)} title="Create an empty playlist">
                <Icon name="plus" size={11} />
                <span>New playlist</span>
              </button>
            )}
            <Icon name="listMusic" size={11} className="om-section-icon" />
          </span>
        </div>
        {plOnly.length === 0 ? (
          <div className="om-pl-empty">
            <Icon name="listMusic" size={18} />
            <p>
              No playlists yet. Create one here, or{' '}
              <button className="om-add-link" onClick={() => setMusicModalOpen(true)}>Add music</button>{' '}
              — paste a Spotify, YouTube, or SoundCloud playlist link.
            </p>
          </div>
        ) : (
          <div className="om-pl-row" ref={bindRailWheel}>
            {plOnly.map((p) => (
              <PlaylistCard
                key={p.id}
                p={p}
                onPlay={() => playOrToggle(p)}
                isCurrent={isPlayingSource(p.id)}
                playing={playing}
              />
            ))}
          </div>
        )}
      </section>

      <section className="om-music-sect">
        <div className="om-section-head">
          <span className="om-section-label mono">Library</span>
          <span className="om-lib-actions">
            <span className="om-lib-search">
              <Icon name="search" size={11} />
              <input
                value={libSearch}
                onChange={(e) => setLibSearch(e.target.value)}
                placeholder="Search songs"
                aria-label="Search the music library"
              />
              {libSearch && (
                <button className="om-lib-search-x" onClick={() => setLibSearch('')} title="Clear search" aria-label="Clear search">
                  <Icon name="x" size={10} />
                </button>
              )}
            </span>
            <LibrarySort value={libSort} onChange={setLibSort} />
            <button
              className="om-lib-act"
              onClick={() => playLibrary()}
              disabled={!library.some(isReady)}
              title="Play the whole library"
            >
              <Icon name="play" size={11} stroke={0} style={{ fill: 'currentColor' }} />
              <span>Play all</span>
            </button>
            <button
              className="om-lib-act"
              onClick={() => playLibrary({ shuffle: true })}
              disabled={!library.some(isReady)}
              title="Play the library in random order"
            >
              <Icon name="shuffle" size={11} />
              <span>Shuffle</span>
            </button>
            <Icon name="music" size={11} className="om-section-icon" />
          </span>
        </div>
        {libLoading ? (
          <div className="om-empty"><div className="om-empty-mark"><Icon name="refresh" size={24} /></div><p>Loading music…</p></div>
        ) : library.length === 0 && libQuery ? (
          <div className="om-empty">
            <div className="om-empty-mark"><Icon name="search" size={24} /></div>
            <p>No songs match “{libQuery}”.</p>
          </div>
        ) : library.length === 0 ? (
          <div className="om-empty">
            <div className="om-empty-mark"><Icon name="music" size={26} /></div>
            <span className="mono om-greet-eyebrow">Nothing here yet</span>
            <h2>No music yet</h2>
            <p>Paste a track link or upload audio files. Whole playlists keep their tracks on the shelf above.</p>
          </div>
        ) : (
          <>
            <MemoGrid memos={library} />
            <div ref={sentinelRef} style={{ height: 1 }} />
            {isFetchingNextPage && (
              <div className="om-empty"><div className="om-empty-mark"><Icon name="refresh" size={24} /></div><p>Loading more…</p></div>
            )}
          </>
        )}
      </section>
    </div>

    {/* Add-music FAB as the bottom-bar island (ADR-021). It morphs into the
        embedded MusicAddModal; the header "Add music" button opens the same one. */}
    <BottomBar
      fab={
        <IslandFab open={musicModalOpen} onOpenChange={setMusicModalOpen} icon="plus" label="Add music" openWidth={320} anchor="center">
          <MusicAddModal embedded />
        </IslandFab>
      }
    />

    {pinModalOpen && (
      <PinHeroModal
        candidates={pinCandidates}
        onPin={pinToHero}
        onCreate={createHeroCard}
        onClose={() => setPinModalOpen(false)}
      />
    )}
    </div>
  );
}
