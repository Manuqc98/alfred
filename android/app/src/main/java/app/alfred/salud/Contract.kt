package app.alfred.salud

import java.time.Duration
import java.time.Instant
import java.time.LocalDate
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.time.temporal.ChronoUnit
import kotlin.math.roundToLong

// Contrato v1 con Alfred (src/alfred/health/schema.py): solo números, fechas y códigos enteros
// de Health Connect. Nunca se envían títulos, notas ni otro texto que hayan escrito otras apps.

data class SleepStage(val stage: Int, val start: Instant, val end: Instant)

data class Sleep(val start: Instant, val end: Instant, val stages: List<SleepStage>)

data class Exercise(val type: Int, val start: Instant, val end: Instant)

data class HeartRate(val min: Long, val avg: Double, val max: Long)

data class RestingHr(val time: Instant, val bpm: Long)

data class Hrv(val time: Instant, val rmssdMs: Double)

/**
 * Un día local del móvil. Los agregados son de ese día; el pulso en reposo y la HRV van por la
 * hora de cada registro, el sueño por el día en que termina y los entrenos por el día en que
 * empiezan.
 */
data class Day(
    val date: LocalDate,
    val steps: Long? = null,
    val activeKcal: Double? = null,
    val heartRate: HeartRate? = null,
    val restingHr: List<RestingHr> = emptyList(),
    val hrv: List<Hrv> = emptyList(),
    val sleep: List<Sleep> = emptyList(),
    val exercise: List<Exercise> = emptyList(),
)

object Contract {
    const val MAX_DAYS = 30L

    // Zepp puede pasar a Health Connect con retraso datos de días ya enviados: esos se repiten siempre
    const val RESEND_DAYS = 2L
    private val MAX_SESSION: Duration = Duration.ofHours(24)

    /** Primer día que hay que enviar: dos antes del último que llegó bien, como mucho 30 días atrás. */
    fun firstDay(lastSent: LocalDate?, today: LocalDate): LocalDate {
        val earliest = today.minusDays(MAX_DAYS - 1)
        val from = lastSent?.minusDays(RESEND_DAYS)
        return when {
            from == null || from < earliest -> earliest
            from > today -> today
            else -> from
        }
    }

    /** Quita lo que Alfred rechazaría, para que un dato raro no tumbe el envío entero. */
    fun sanitize(day: Day): Day = day.copy(
        steps = day.steps?.takeIf { it in 0..200_000 },
        activeKcal = day.activeKcal?.takeIf { it.isFinite() && it in 0.0..20_000.0 },
        heartRate = day.heartRate?.takeIf {
            it.min in 20..250 && it.max in 20..250 && it.avg.isFinite() && it.avg in 20.0..250.0
        },
        restingHr = day.restingHr.filter { it.bpm in 20..200 }.take(100),
        hrv = day.hrv.filter { it.rmssdMs.isFinite() && it.rmssdMs in 1.0..300.0 }.take(3000),
        sleep = day.sleep.filter { validInterval(it.start, it.end) }
            .map { session ->
                session.copy(
                    stages = session.stages
                        .filter { it.stage in 0..7 && validInterval(it.start, it.end) }
                        .take(500),
                )
            }
            .take(10),
        exercise = day.exercise.filter { validInterval(it.start, it.end) }
            .map { if (it.type in 0..999) it else it.copy(type = 0) }
            .take(50),
    )

    fun encode(days: List<Day>, zone: ZoneId): String {
        val encoded = days.joinToString(",") { encodeDay(it, zone) }
        return """{"version":1,"days":[$encoded]}"""
    }

    private fun validInterval(start: Instant, end: Instant): Boolean {
        val from = start.truncatedTo(ChronoUnit.SECONDS)
        val to = end.truncatedTo(ChronoUnit.SECONDS)
        return from < to && Duration.between(from, to) <= MAX_SESSION
    }

    private fun encodeDay(day: Day, zone: ZoneId): String {
        fun time(moment: Instant) =
            "\"" + DateTimeFormatter.ISO_OFFSET_DATE_TIME.format(
                moment.truncatedTo(ChronoUnit.SECONDS).atZone(zone).toOffsetDateTime(),
            ) + "\""

        fun interval(start: Instant, end: Instant) = "\"start\":${time(start)},\"end\":${time(end)}"

        val fields = mutableListOf("\"date\":\"${day.date}\"")
        day.steps?.let { fields += "\"steps\":$it" }
        day.activeKcal?.let { fields += "\"active_kcal\":${decimal(it)}" }
        day.heartRate?.let {
            fields += "\"heart_rate\":{\"min\":${it.min},\"avg\":${decimal(it.avg)},\"max\":${it.max}}"
        }
        if (day.restingHr.isNotEmpty()) {
            fields += "\"resting_hr\":[" + day.restingHr.joinToString(",") {
                "{\"time\":${time(it.time)},\"bpm\":${it.bpm}}"
            } + "]"
        }
        if (day.hrv.isNotEmpty()) {
            fields += "\"hrv\":[" + day.hrv.joinToString(",") {
                "{\"time\":${time(it.time)},\"rmssd_ms\":${decimal(it.rmssdMs)}}"
            } + "]"
        }
        if (day.sleep.isNotEmpty()) {
            fields += "\"sleep\":[" + day.sleep.joinToString(",") { session ->
                val stages = session.stages.joinToString(",") {
                    "{\"stage\":${it.stage},${interval(it.start, it.end)}}"
                }
                "{${interval(session.start, session.end)},\"stages\":[$stages]}"
            } + "]"
        }
        if (day.exercise.isNotEmpty()) {
            fields += "\"exercise\":[" + day.exercise.joinToString(",") {
                "{\"type\":${it.type},${interval(it.start, it.end)}}"
            } + "]"
        }
        return "{" + fields.joinToString(",") + "}"
    }

    // Dos decimales con punto, sin depender del idioma del móvil
    private fun decimal(value: Double): String = ((value * 100).roundToLong() / 100.0).toString()
}
