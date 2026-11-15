package app.alfred.salud

import java.time.LocalTime
import java.time.ZonedDateTime

/** Horas locales de la sincronización automática: antes del briefing de las 08:00 y por la noche. */
object SyncSchedule {
    val TIMES: List<LocalTime> = listOf(LocalTime.of(7, 30), LocalTime.of(22, 0))

    /** La próxima vez que el reloj local marca `time`, con los cambios de hora ya contados. */
    fun next(time: LocalTime, now: ZonedDateTime): ZonedDateTime {
        val today = now.toLocalDate().atTime(time).atZone(now.zone)
        return if (today.isAfter(now)) today else now.toLocalDate().plusDays(1).atTime(time).atZone(now.zone)
    }
}
