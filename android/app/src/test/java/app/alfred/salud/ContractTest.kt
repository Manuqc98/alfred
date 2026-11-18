package app.alfred.salud

import java.io.File
import java.time.Instant
import java.time.LocalDate
import java.time.ZoneId
import java.time.ZonedDateTime
import org.junit.Assert.assertEquals
import org.junit.Test

class ContractTest {

    private val zone = ZoneId.of("Europe/Madrid")

    private fun at(day: Int, hour: Int, minute: Int = 0): Instant =
        ZonedDateTime.of(2026, 11, day, hour, minute, 0, 0, zone).toInstant()

    @Test
    fun encodesTheExampleSharedWithAlfred() {
        val day = Day(
            date = LocalDate.of(2026, 11, 14),
            steps = 9840,
            activeKcal = 412.4,
            heartRate = HeartRate(48, 71.5, 152),
            restingHr = listOf(RestingHr(at(14, 7, 30), 54)),
            hrv = listOf(Hrv(at(14, 3).plusMillis(400), 46.2)), // Las fracciones de segundo se truncan
            sleep = listOf(
                Sleep(
                    at(13, 23, 30),
                    at(14, 7),
                    listOf(SleepStage(5, at(13, 23, 30), at(14, 1)), SleepStage(4, at(14, 1), at(14, 7))),
                ),
            ),
            exercise = listOf(Exercise(70, at(14, 18), at(14, 19))),
        )

        // El mismo fichero que tests/test_health.py valida contra el esquema de Alfred
        val expected = File("../../tests/fixtures/health_contract_v1.json").readText().trim()
        assertEquals(expected, Contract.encode(listOf(day, Day(LocalDate.of(2026, 11, 15))), zone))
    }

    @Test
    fun sanitizeDropsWhatAlfredWouldReject() {
        val day = Contract.sanitize(
            Day(
                date = LocalDate.of(2026, 11, 14),
                steps = 500_000,
                activeKcal = Double.NaN,
                heartRate = HeartRate(5, 60.0, 300),
                restingHr = listOf(RestingHr(at(14, 7), 54), RestingHr(at(14, 8), 0)),
                hrv = listOf(Hrv(at(14, 3), 0.2), Hrv(at(14, 4), 40.0)),
                sleep = listOf(
                    Sleep(at(14, 7), at(14, 7), emptyList()),
                    Sleep(
                        at(13, 23),
                        at(14, 7),
                        listOf(SleepStage(9, at(13, 23), at(14, 1)), SleepStage(5, at(14, 1), at(14, 2))),
                    ),
                ),
                exercise = listOf(
                    Exercise(1234, at(14, 18), at(14, 19)),
                    Exercise(70, at(14, 18), at(15, 20)), // Más de 24 h
                ),
            ),
        )

        assertEquals(null, day.steps)
        assertEquals(null, day.activeKcal)
        assertEquals(null, day.heartRate)
        assertEquals(listOf(54L), day.restingHr.map { it.bpm })
        assertEquals(listOf(40.0), day.hrv.map { it.rmssdMs })
        assertEquals(1, day.sleep.size)
        assertEquals(listOf(5), day.sleep[0].stages.map { it.stage })
        assertEquals(listOf(0), day.exercise.map { it.type }) // Tipo desconocido: «otro»
    }

    @Test
    fun resendsTwoDaysBeforeTheLastThatArrivedAndAtMostThirtyDays() {
        val today = LocalDate.of(2026, 11, 14)

        assertEquals(LocalDate.of(2026, 10, 16), Contract.firstDay(null, today))
        assertEquals(LocalDate.of(2026, 11, 12), Contract.firstDay(today, today))
        assertEquals(LocalDate.of(2026, 11, 9), Contract.firstDay(LocalDate.of(2026, 11, 11), today))
        assertEquals(LocalDate.of(2026, 10, 16), Contract.firstDay(LocalDate.of(2026, 1, 1), today))
        assertEquals(today, Contract.firstDay(LocalDate.of(2026, 12, 1), today))
    }
}
