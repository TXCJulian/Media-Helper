import { useId, useState } from 'react'
import DirectorySelect from '../ui/DirectorySelect'
import FormSection from '../ui/FormSection'
import SegmentedControl from '../ui/SegmentedControl'
import StyledSelect from '../ui/StyledSelect'
import ToggleSwitch from '../ui/ToggleSwitch'
import type { DirectoryEntry, DownloadForm } from '@/types'
import { ChevronRightIcon } from '@/components/ui/icons'

const CONTAINERS: Record<string, { label: string; value: string }[]> = {
  video: [
    { label: 'Auto', value: 'auto' },
    { label: 'MP4', value: 'mp4' },
    { label: 'MKV', value: 'mkv' },
    { label: 'WebM', value: 'webm' },
    { label: 'MOV', value: 'mov' },
  ],
  audio: [
    { label: 'Auto', value: 'auto' },
    { label: 'MP3', value: 'mp3' },
    { label: 'M4A', value: 'm4a' },
    { label: 'FLAC', value: 'flac' },
    { label: 'Opus', value: 'opus' },
    { label: 'WAV', value: 'wav' },
  ],
  thumbnail: [
    { label: 'Auto', value: 'auto' },
    { label: 'JPG', value: 'jpg' },
    { label: 'PNG', value: 'png' },
    { label: 'WebP', value: 'webp' },
  ],
}

const RECODE: Record<string, { label: string; value: string }[]> = {
  video: [
    { label: 'No re-encode', value: 'auto' },
    { label: 'H.264', value: 'h264' },
    { label: 'H.265', value: 'h265' },
    { label: 'VP9', value: 'vp9' },
    { label: 'AV1', value: 'av1' },
  ],
  audio: [
    { label: 'No re-encode', value: 'auto' },
    { label: 'MP3', value: 'mp3' },
    { label: 'FLAC', value: 'flac' },
    { label: 'AAC', value: 'aac' },
    { label: 'Opus', value: 'opus' },
  ],
  thumbnail: [],
}

const VIDEO_QUALITY = [
  { label: 'Best', value: 'best' },
  { label: '2160p', value: '2160p' },
  { label: '1440p', value: '1440p' },
  { label: '1080p', value: '1080p' },
  { label: '720p', value: '720p' },
  { label: '480p', value: '480p' },
  { label: 'Worst', value: 'worst' },
]

const AUDIO_QUALITY = [
  { label: 'Best', value: 'best' },
  { label: '320kbps', value: '320kbps' },
  { label: '256kbps', value: '256kbps' },
  { label: '192kbps', value: '192kbps' },
  { label: '128kbps', value: '128kbps' },
  { label: '96kbps', value: '96kbps' },
  { label: 'Worst', value: 'worst' },
]

const LOUDNESS_MIN = -30
const LOUDNESS_MAX = -5

/**
 * Number field that keeps partial or out-of-range input ("", "-", "-1",
 * "18") local, so it never reaches the form. Only a target within
 * [LOUDNESS_MIN, LOUDNESS_MAX] is sent; leaving the field snaps the text
 * back to the last value that was.
 */
function LoudnessTargetInput({
  value,
  onChange,
}: {
  value: number
  onChange: (n: number) => void
}) {
  const id = useId()
  const [text, setText] = useState(String(value))
  return (
    <>
      <label className="field-label" htmlFor={id}>
        Target (LUFS)
      </label>
      <input
        id={id}
        type="number"
        step="1"
        min="-30"
        max="-5"
        value={text}
        onChange={(e) => {
          setText(e.target.value)
          const n = Number.parseFloat(e.target.value)
          // Only in-range values leave the field: backspacing "-18" passes
          // through "-1", which the backend would clamp to the loudest -5.
          if (Number.isFinite(n) && n >= LOUDNESS_MIN && n <= LOUDNESS_MAX) onChange(n)
        }}
        onBlur={() => setText(String(value))}
        className="input-field input-cyan"
      />
    </>
  )
}

interface Props {
  form: DownloadForm
  onChange: (patch: Partial<DownloadForm>) => void
  directories: DirectoryEntry[]
  onRefreshDirectories: () => void
  isRefreshingDirectories: boolean
  showBaseLabel?: boolean
  search: string
  onSearchChange: (search: string) => void
}

export default function DownloadOptions({
  form,
  onChange,
  directories,
  onRefreshDirectories,
  isRefreshingDirectories,
  showBaseLabel,
  search,
  onSearchChange,
}: Props) {
  const [showAdvanced, setShowAdvanced] = useState(false)
  const isThumbnail = form.type === 'thumbnail'
  const quality = form.type === 'audio' ? AUDIO_QUALITY : VIDEO_QUALITY

  return (
    <>
      <FormSection label="Media">
        <div className="space-y-4">
          <SegmentedControl
            options={[
              { label: 'Video', value: 'video' },
              { label: 'Audio', value: 'audio' },
              { label: 'Thumbnail', value: 'thumbnail' },
            ]}
            value={form.type}
            onChange={(v) =>
              onChange({
                type: v as DownloadForm['type'],
                codec: 'auto',
                format: 'auto',
                quality: 'best',
              })
            }
          />

          <div className={`grid gap-3 ${isThumbnail ? 'sm:grid-cols-1' : 'sm:grid-cols-2'}`}>
            <StyledSelect
              color="cyan"
              label="Format"
              options={CONTAINERS[form.type] ?? []}
              value={form.format}
              onChange={(v) => onChange({ format: v })}
            />
            {!isThumbnail && (
              <StyledSelect
                color="cyan"
                label="Quality"
                options={quality}
                value={form.quality}
                onChange={(v) => onChange({ quality: v })}
              />
            )}
          </div>
        </div>
      </FormSection>

      <FormSection label="Destination">
        <div className="space-y-3">
          <input
            type="text"
            value={search}
            onChange={(e) => onSearchChange(e.target.value)}
            placeholder="Filter directories"
            className="input-field input-cyan"
          />
          <DirectorySelect
            color="cyan"
            directories={directories}
            onRefresh={onRefreshDirectories}
            isLoading={isRefreshingDirectories}
            value={form.output_dir}
            base={form.base}
            onChange={(path, base) => onChange({ output_dir: path, base })}
            onClear={() => onChange({ output_dir: '', base: '' })}
            showBaseLabel={showBaseLabel}
          />
        </div>
      </FormSection>

      <FormSection label="Queue">
        <SegmentedControl
          options={[
            { label: 'Start now', value: 'yes' },
            { label: 'Hold in queue', value: 'no' },
          ]}
          value={form.auto_start ? 'yes' : 'no'}
          onChange={(v) => onChange({ auto_start: v === 'yes' })}
        />

        <div className="mt-3">
          <button
            type="button"
            onClick={() => setShowAdvanced(!showAdvanced)}
            aria-expanded={showAdvanced}
            className="flex h-8 cursor-pointer items-center gap-2 border-none bg-none p-0 font-[Geist,sans-serif] text-[13px] text-[var(--text-secondary)] transition-colors duration-150 hover:text-[var(--text-primary)]"
          >
            <span
              className={`flex text-[var(--text-tertiary)] transition-transform duration-150 ${showAdvanced ? 'rotate-90' : ''}`}
            >
              <ChevronRightIcon size={16} />
            </span>
            Advanced options
          </button>

          {showAdvanced && (
            <div className="mt-3 space-y-4 rounded-lg border border-[var(--border)] bg-[rgba(0,0,0,0.2)] p-4">
              <div className="grid gap-3 sm:grid-cols-2">
                <div>
                  <label className="field-label">Subfolder</label>
                  <input
                    type="text"
                    value={form.sub_folder}
                    placeholder="e.g. music/albums"
                    onChange={(e) => onChange({ sub_folder: e.target.value })}
                    className="input-field input-cyan"
                  />
                </div>
                <div>
                  <label className="field-label">Playlist item limit</label>
                  <input
                    type="number"
                    min="0"
                    value={form.item_limit}
                    placeholder="0 for no limit"
                    onChange={(e) => onChange({ item_limit: Number(e.target.value) || 0 })}
                    className="input-field input-cyan"
                  />
                </div>
              </div>

              <div className="grid gap-3 sm:grid-cols-2">
                <div>
                  <label className="field-label">Filename prefix</label>
                  <input
                    type="text"
                    value={form.custom_prefix}
                    placeholder="Added before the title"
                    onChange={(e) => onChange({ custom_prefix: e.target.value })}
                    className="input-field input-cyan"
                  />
                </div>
                <div>
                  <label className="field-label">Filename</label>
                  <input
                    type="text"
                    value={form.custom_filename}
                    placeholder="Defaults to the title"
                    onChange={(e) => onChange({ custom_filename: e.target.value })}
                    className="input-field input-cyan"
                  />
                </div>
              </div>

              {!isThumbnail && (
                <div className="sm:max-w-[50%]">
                  <StyledSelect
                    color="cyan"
                    label="Re-encode to codec"
                    options={RECODE[form.type] ?? []}
                    value={form.codec}
                    onChange={(v) => onChange({ codec: v })}
                  />
                  {form.codec !== 'auto' && (
                    <p className="mt-1 text-[12px] leading-snug text-[var(--text-tertiary)]">
                      Re-encoding runs after the download and usually takes longer than the download
                      itself. Leave this on “No re-encode” unless you need a specific codec.
                    </p>
                  )}
                </div>
              )}

              {!isThumbnail && (
                <div>
                  <ToggleSwitch
                    color="cyan"
                    label="Normalize loudness"
                    checked={form.normalize_loudness}
                    onChange={(checked) => onChange({ normalize_loudness: checked })}
                  />
                  {form.normalize_loudness && (
                    <div className="mt-2 sm:max-w-[50%]">
                      <LoudnessTargetInput
                        value={form.loudness_target}
                        onChange={(n) => onChange({ loudness_target: n })}
                      />
                      <p className="mt-1 text-[12px] leading-snug text-[var(--text-tertiary)]">
                        Brings every file to the same loudness. The audio will be re-encoded.
                      </p>
                    </div>
                  )}
                </div>
              )}
            </div>
          )}
        </div>
      </FormSection>
    </>
  )
}
