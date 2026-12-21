package it.binario.app

import it.binario.app.data.gtfs.EmbeddedGtfsPacks
import it.binario.app.data.provider.ProviderResult
import it.binario.app.data.provider.ProviderWarning
import java.time.LocalDate

/**
 * The real-pack tests and the packs that have ended. A pack whose next timetable is not published yet ends before the
 * day searched (Trenord, TFT, ÖBB and Mi.Co.Tra. on 12 December 2026, at the timetable change): the planner leaves it
 * out and says so ([ProviderWarning.STALE_SOURCE]), and the checks of its own trains wait for the refresh that brings
 * the new timetable instead of failing on a feed nobody can update.
 */
object BundledPackDays {
    /** The bundled pack [sourceId] runs on [day] (true for a pack without a known last day). */
    fun covers(sourceId: String, day: LocalDate): Boolean =
        EmbeddedGtfsPacks.forBuild(personalSources = true).filter { it.sourceId.value == sourceId }
            .any { pack -> pack.lastServiceDate?.let { !day.isAfter(it) } ?: true }

    /** The value of a complete answer, or of one that only says an ended pack was left out; null otherwise. */
    fun <T> completeOrStale(result: ProviderResult<T>): T? = when (result) {
        is ProviderResult.Success -> result.value
        is ProviderResult.Partial -> result.value.takeIf { result.warnings == setOf(ProviderWarning.STALE_SOURCE) }
        else -> null
    }
}
