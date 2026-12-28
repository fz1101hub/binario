package it.binario.app.data.journey

import org.junit.Assume.assumeTrue
import it.binario.app.BundledPackDays
import it.binario.app.TestAssets
import it.binario.app.data.Station
import it.binario.app.data.catalog.EmbeddedCuratedRailStationCatalog
import it.binario.app.data.core.JourneyOption
import it.binario.app.data.core.LegMode
import it.binario.app.data.core.ServiceKind
import it.binario.app.data.core.StationId
import it.binario.app.data.gtfs.EmbeddedGtfsPacks
import it.binario.app.data.provider.JourneySearchRequest
import it.binario.app.data.provider.ProviderErrorKind
import it.binario.app.data.provider.ProviderResult
import java.time.LocalDate
import java.time.LocalTime
import java.time.ZoneId
import java.time.ZonedDateTime
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * The planner on the packs and the catalogue shipped in the APK. The expected trains belong to the bundled
 * timetables (valid until December 2026; Italo until the timetable change of 13 December): a pack refresh may change
 * them, never the structure checked here.
 */
class EmbeddedGtfsJourneyRealPacksTest {
    // Foreign packs read whole (the full ZIP once the APK bundles their border subset): trains beyond the zone stay.
    private val openAsset = { path: String -> TestAssets.openFull(path) }
    private val stations: List<Station> by lazy { EmbeddedCuratedRailStationCatalog(openAsset).load() }
    private val zone = ZoneId.of("Europe/Rome")
    /** A winter weekday of the 2027 timetable (Wednesday 13 January 2027), inside every refreshed pack. */
    private val wednesday = LocalDate.of(2027, 1, 13)

    private fun station(name: String): Station = stations.single { it.name == name }

    private fun request(from: String, to: String, time: String, day: LocalDate = wednesday) = JourneySearchRequest(
        origin = StationId(station(from).id),
        destination = StationId(station(to).id),
        departureAt = ZonedDateTime.of(day, LocalTime.parse(time), zone)
    )

    private fun options(result: ProviderResult<List<JourneyOption>>): List<JourneyOption> =
        BundledPackDays.completeOrStale(result) ?: throw AssertionError("Expected a complete result, got $result")

    private fun JourneyOption.summary(): String = legs.joinToString(" | ") { leg ->
        "${leg.lineLabel} ${leg.publicNumber} ${leg.originLabel} ${leg.scheduledDeparture.toLocalTime()}-" +
            "${leg.scheduledArrival.toLocalTime()} ${leg.destinationLabel}"
    }

    @Test fun `Lodi to Lecco needs one change in Milan on the Trenord pack`() = runBlocking {
        assumeTrue("Trenord's pack has ended", BundledPackDays.covers("lombardia-trenord-gtfs", wednesday))
        val provider = EmbeddedGtfsJourneyProvider.create(openAsset)
        val found = options(provider.searchJourneys(request("Lodi", "Lecco", "08:00")))
        assertEquals(6, found.size)
        assertEquals("R38 10894 Lodi 08:09-08:50 Milano Greco Pirelli | S8 24828 Milano Greco Pirelli 08:59-09:54 Lecco", found[0].summary())
        assertEquals(1, found[0].transfers)
        assertEquals(StationId("curated:S01326"), found[0].legs[0].destination)
        // Milano Centrale is a large hub: the change there keeps at least ten minutes.
        val viaCentrale = found.first { option -> option.legs.any { it.destinationLabel == "Milano Centrale" } }
        assertEquals("RE11 2158 Lodi 08:14-08:46 Milano Centrale | RE8 2818 Milano Centrale 09:19-09:59 Lecco", viaCentrale.summary())
        assertTrue(found.all { option -> option.legs.all { it.runId!!.value.startsWith("lombardia-trenord-gtfs:") } })
        assertEquals(found.sortedBy { it.departure }, found)
        assertTrue(found.all { it.transfers in 1..2 })
    }

    @Test fun `Brunico to Merano changes at Fortezza and Bolzano on the South Tyrol pack`() = runBlocking {
        val provider = EmbeddedGtfsJourneyProvider.create(openAsset, EmbeddedGtfsPacks.all.filter { it.sourceId.value == "alto-adige-sta-gtfs" })
        val first = options(provider.searchJourneys(request("Brunico Bruneck", "Merano Meran", "08:00"))).first()
        assertEquals(
            "REG 1838 Brunico Bruneck 08:01-08:40 Fortezza Franzensfeste | REG 17167 Fortezza Franzensfeste 08:45-09:29 Bolzano Bozen | " +
                "REG 17119 Bolzano Bozen 09:35-10:15 Merano Meran",
            first.summary()
        )
        assertEquals(2, first.transfers)
    }

    @Test fun `Merano to Innsbruck changes between the South Tyrol and the OeBB packs at the Brenner`() = runBlocking {
        assumeTrue("ÖBB's pack has ended", BundledPackDays.covers("oebb-gtfs", wednesday))
        val provider = EmbeddedGtfsJourneyProvider.create(openAsset)
        val first = options(provider.searchJourneys(request("Merano Meran", "Innsbruck Hbf.", "08:00"))).first()
        // 5211 Brennero - Innsbruck is in the South Tyrol and in the ÖBB packs. No national pack serves Innsbruck, so
        // the packs serving it come first, the foreign ones before the Italian regional one: the ÖBB copy is kept.
        assertEquals("REG 17128 Merano Meran 08:16-10:22 Brennero Brenner | S3 S 5211 Brennero Brenner 10:33-11:11 Innsbruck Hbf.", first.summary())
        assertEquals(StationId("curated:S02001"), first.legs[0].destination)
        assertEquals(
            listOf("alto-adige-sta-gtfs", "oebb-gtfs"),
            first.legs.map { it.runId!!.value.substringBefore(':') }
        )
    }

    @Test fun `Domodossola to Milano adds the Trenitalia regionals to the EuroCity trains, each run once`() = runBlocking {
        val found = options(EmbeddedGtfsJourneyProvider.create(openAsset).searchJourneys(request("Domodossola", "Milano Centrale", "07:00")))
        // Trenord's 2027 timetable adds the RE4 Domodossola - Milano, first; the EuroCity trains follow. (The REG 10217 +
        // RV 2017 of 07:25, still in Trenitalia's pack, no longer makes the options: the RE4 2417 leaves later and
        // arrives first.)
        assertEquals("RE4 2417 Domodossola 07:56-09:36 Milano Centrale", found[0].summary())
        val summaries = found.map { it.summary() }
        assertTrue(summaries.toString(), "EC 41 Domodossola 08:17-09:51 Milano Centrale" in summaries)
        assertTrue(summaries.toString(), found.any { option -> option.legs.any { it.runId!!.value.startsWith("lombardia-trenord-gtfs:") } })
        // EC 41 is in the Swiss and in the Trenitalia pack: one option, from the Trenitalia pack (a national pack serves
        // both Domodossola and Milano, so the national packs come first).
        assertEquals(1, found.count { option -> option.legs.any { it.publicNumber == "41" } })
        assertEquals("trenitalia-gtfs", found.single { option -> option.legs.any { it.publicNumber == "41" } }.legs.single().runId!!.value.substringBefore(':'))
        assertTrue(found.flatMap { it.legs }.any { it.runId!!.value.startsWith("trenitalia-gtfs:") })
        assertEquals(found.map { it.id }.distinct(), found.map { it.id })
    }

    @Test fun `Merano to Roma combines the South Tyrol, Trenitalia and Italo packs`() = runBlocking {
        val found = options(EmbeddedGtfsJourneyProvider.create(openAsset).searchJourneys(request("Merano Meran", "Roma Termini", "07:00")))
        assertEquals(
            "REG 17106 Merano Meran 07:46-08:26 Bolzano Bozen | FR 9721 Bolzano Bozen 08:45-11:46 Milano Centrale | " +
                "FR 9627 Milano Centrale 11:59-15:14 Roma Termini",
            found[0].summary()
        )
        assertEquals(6, found.size)
        val sources = found.flatMap { it.legs }.filter { it.mode != LegMode.WALK }.map { it.runId!!.value.substringBefore(':') }.toSet()
        assertTrue(sources.containsAll(listOf("alto-adige-sta-gtfs", "trenitalia-gtfs", "italo-gtfs")))
        assertTrue(found.all { it.transfers <= 2 })
        // The EuroCity's pack calls its stop "Verona", a name the catalogue does not know, 14 m from Verona Porta
        // Nuova: it is that station, so there is no walk between two names of it and the change keeps the large hub's
        // 10 minutes.
        assertTrue(found.flatMap { it.legs }.none { it.mode == LegMode.WALK })
        // In the 2026 timetable the EC 81 (Bolzano 11:31 - Verona 12:59) met the Italo 8959 there; the South Tyrol pack's
        // 2027 timetable has no EC 81 (its EuroCity trains are 80, 82-89 and 1281). Whichever EuroCity an option takes
        // to Verona Porta Nuova, the change there keeps the large hub's 10 minutes.
        for (option in found) {
            option.legs.filter { it.mode != LegMode.WALK }.zipWithNext { arriving, leaving ->
                if (arriving.lineLabel == "EC" && arriving.destinationLabel == "Verona Porta Nuova") {
                    assertTrue(option.summary(), java.time.Duration.between(arriving.scheduledArrival, leaving.scheduledDeparture).toMinutes() >= 10)
                }
            }
        }
    }

    @Test fun `Venezia to Cortina takes the ItaloBus from Mestre`() = runBlocking {
        val option = options(EmbeddedGtfsJourneyProvider.create(openAsset).searchJourneys(request("Venezia S. Lucia", "Cortina D'Ampezzo", "08:00"))).single()
        assertEquals(
            "REG 17180 Venezia S. Lucia 10:04-10:15 Venezia Mestre | ItaloBus 1060 Venezia Mestre 10:20-13:10 Cortina D'Ampezzo",
            option.summary()
        )
        assertEquals(listOf(LegMode.TRAIN, LegMode.BUS), option.legs.map { it.mode })
    }

    @Test fun `Firenze to Siena on the Trenitalia regionals and Aosta to Ivrea on its buses`() = runBlocking {
        val provider = EmbeddedGtfsJourneyProvider.create(openAsset)
        val siena = options(provider.searchJourneys(request("Firenze S. M. Novella", "Siena", "08:00")))
        assertEquals("REG 18203 Firenze S. M. Novella 08:10-09:38 Siena", siena[0].summary())
        assertEquals(6, siena.size)
        val ivrea = options(provider.searchJourneys(request("Aosta", "Ivrea", "08:00")))
        // The first option leaves Aosta on Trenitalia's coach: the whole way (AO042 08:16 - 09:26 in the pins of 30
        // November and 21 December) or to Pont Saint Martin and its train from there (the pin of 14 December), as the
        // weekly refresh brings them. Every coach leg is the operator's bus.
        val first = ivrea[0]
        assertEquals(ivrea.joinToString("\n") { it.summary() }, LegMode.BUS, first.legs.first().mode)
        assertEquals("Aosta", first.legs.first().originLabel)
        assertEquals("Ivrea", first.legs.last().destinationLabel)
        assertTrue(first.legs.all { it.runId!!.value.startsWith("trenitalia-gtfs:") })
        assertTrue(ivrea.all { option -> option.legs.filter { it.mode == LegMode.BUS }.all { it.serviceKind == ServiceKind.BUS } })
    }

    @Test fun `Matera is covered by the FAL pack, Gallipoli by none`() = runBlocking {
        // Matera is served by FAL trains (gtfs-transit/, from the National Access Point, when the build has the pack)
        // and FrecciaLink coaches, which are not in the Trenitalia feed.
        val provider = EmbeddedGtfsJourneyProvider.create(openAsset)
        // FAL's pack ends on 31 December 2026 until its next timetable is built: checked while it runs on the day.
        if (EmbeddedGtfsPacks.all.any { it.sourceId.value == "fal-basilicata-puglia" } && BundledPackDays.covers("fal-basilicata-puglia", wednesday)) {
            val matera = provider.searchJourneys(request("Bari", "Matera Centrale FAL", "07:00"))
            val legs = options(matera).flatMap { it.legs }
            assertTrue(legs.any { it.runId?.value?.startsWith("fal-basilicata-puglia:") == true })
        }
        // Ferrovie del Sud Est publishes no timetable on the access point.
        val gallipoli = provider.searchJourneys(request("Lecce", "Gallipoli", "07:00"))
        assertEquals(ProviderErrorKind.NOT_SUPPORTED, (gallipoli as ProviderResult.Failure).error.kind)
    }

    @Test fun `search times on the bundled packs`() = runBlocking {
        val provider = EmbeddedGtfsJourneyProvider.create(openAsset)
        fun timed(block: suspend () -> Unit): Long = runBlocking {
            val started = System.nanoTime()
            block()
            (System.nanoTime() - started) / 1_000_000
        }
        val cold = timed { options(provider.searchJourneys(request("Lodi", "Lecco", "08:00"))) }
        val warm = timed { options(provider.searchJourneys(request("Lodi", "Lecco", "08:00"))) }
        val otherTime = timed { options(provider.searchJourneys(request("Lodi", "Lecco", "13:00"))) }
        val nextDayWindow = timed { options(provider.searchJourneys(request("Lodi", "Lecco", "21:00"))) }
        val swissCold = timed { options(provider.searchJourneys(request("Milano Centrale", "Mendrisio", "08:00"))) }
        val swissWarm = timed { options(provider.searchJourneys(request("Milano Centrale", "Mendrisio", "09:00"))) }
        val crossPackCold = timed { options(provider.searchJourneys(request("Merano Meran", "Innsbruck Hbf.", "08:00"))) }
        val crossPackWarm = timed { options(provider.searchJourneys(request("Bolzano Bozen", "Innsbruck Hbf.", "08:00"))) }
        // The national packs on a fresh provider: first search, the same search cached, then other national searches.
        val national = EmbeddedGtfsJourneyProvider.create(openAsset)
        val nationalCold = timed { options(national.searchJourneys(request("Merano Meran", "Roma Termini", "07:00"))) }
        val nationalWarm = timed { options(national.searchJourneys(request("Merano Meran", "Roma Termini", "07:00"))) }
        val nationalOther = timed { options(national.searchJourneys(request("Domodossola", "Milano Centrale", "07:00"))) }
        val busCrossPack = timed { options(national.searchJourneys(request("Venezia S. Lucia", "Cortina D'Ampezzo", "08:00"))) }
        val nationalBus = timed { options(national.searchJourneys(request("Milano Centrale", "Potenza Centrale", "07:00"))) }
        println(
            "JOURNEY_PERF coldFirstSearchMs=$cold warmMs=$warm otherTimeMs=$otherTime nextDayWindowMs=$nextDayWindow " +
                "swissColdMs=$swissCold swissWarmMs=$swissWarm crossPackColdMs=$crossPackCold crossPackWarmMs=$crossPackWarm " +
                "cachedDays=${provider.cachedDaysForTest()} cachedBytes=${provider.cachedBytesForTest()} " +
                "nationalColdMs=$nationalCold nationalWarmMs=$nationalWarm nationalOtherMs=$nationalOther " +
                "busCrossPackMs=$busCrossPack nationalBusMs=$nationalBus nationalCachedBytes=${national.cachedBytesForTest()}"
        )
        // Once the day arrays are cached a search is a scan of a few tens of thousands of connections; the bound is
        // loose for slow CI machines, the measured values are reported above.
        assertTrue("warm search took $warm ms", warm < 1_000)
        assertTrue("warm Swiss search took $swissWarm ms", swissWarm < 1_000)
        assertTrue("warm cross-pack search took $crossPackWarm ms", crossPackWarm < 1_000)
        assertTrue("warm national search took $nationalWarm ms", nationalWarm < 1_000)
        assertTrue(provider.cachedBytesForTest() <= GtfsJourneyPlannerSettings().maxCachedBytes)
        assertTrue(national.cachedBytesForTest() <= GtfsJourneyPlannerSettings().maxCachedBytes)
    }
}
