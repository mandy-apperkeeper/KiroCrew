import { useSharedCrewCapacity } from '../../hooks/sharedCrew/useSharedCrew'
import { StartNowButton, useStartNowAllowed } from '../chat/shared-crew/StartNowButton'

/** The row's Start now. It reads the capacity query the chat's queued line shares, so a failed refresh warns here too. */
export function RowStartNow({ slotKey, workId }: { slotKey: string; workId: string | undefined }) {
  const capacity = useSharedCrewCapacity(useStartNowAllowed() && !!workId)
  return <StartNowButton slotKey={slotKey} workId={workId} feedbackOverlay countUnknown={capacity.isError} />
}
