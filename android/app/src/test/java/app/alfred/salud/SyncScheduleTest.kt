package app.alfred.salud

import java.time.LocalTime
import java.time.ZoneId
import java.time.ZonedDateTime
import org.junit.Assert.assertEquals
import org.junit.Test

class SyncScheduleTest {

    private val zone = ZoneId.of("Europe/Madrid")

    @Test
    fun nextRunKeepsTheLocalTimeAcrossDaylightSavingChanges() {
        val morning = LocalTime.of(7, 30)
        // Sábado 27/03/2027 a las 08:00 CET; el domingo se adelanta la hora
        val saturday = ZonedDateTime.of(2027, 3, 27, 8, 0, 0, 0, zone)

        val next = SyncSchedule.next(morning, saturday)

        assertEquals(ZonedDateTime.of(2027, 3, 28, 7, 30, 0, 0, zone), next)
        assertEquals(7, next.hour) // A las 07:30 de verano, no a las 08:30
        assertEquals(
            ZonedDateTime.of(2027, 3, 27, 22, 0, 0, 0, zone),
            SyncSchedule.next(LocalTime.of(22, 0), saturday),
        )
        // Justo a la hora ya cuenta como pasada
        assertEquals(saturday.plusDays(1), SyncSchedule.next(LocalTime.of(8, 0), saturday))
    }
}
