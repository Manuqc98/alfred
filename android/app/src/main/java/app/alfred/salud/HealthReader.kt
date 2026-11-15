package app.alfred.salud

import androidx.health.connect.client.HealthConnectClient
import androidx.health.connect.client.permission.HealthPermission
import androidx.health.connect.client.records.ActiveCaloriesBurnedRecord
import androidx.health.connect.client.records.ExerciseSessionRecord
import androidx.health.connect.client.records.HeartRateRecord
import androidx.health.connect.client.records.HeartRateVariabilityRmssdRecord
import androidx.health.connect.client.records.Record
import androidx.health.connect.client.records.RestingHeartRateRecord
import androidx.health.connect.client.records.SleepSessionRecord
import androidx.health.connect.client.records.StepsRecord
import androidx.health.connect.client.records.metadata.DataOrigin
import androidx.health.connect.client.request.AggregateGroupByPeriodRequest
import androidx.health.connect.client.request.ReadRecordsRequest
import androidx.health.connect.client.time.TimeRangeFilter
import java.time.Duration
import java.time.Instant
import java.time.LocalDate
import java.time.Period
import java.time.ZoneId
import kotlin.reflect.KClass

/** Lee de Health Connect, solo con permisos de lectura, los días que hay que enviar a Alfred. */
class HealthReader(private val client: HealthConnectClient, private val zone: ZoneId) {

    companion object {
        val READ_PERMISSIONS: Set<String> = setOf(
            HealthPermission.getReadPermission(SleepSessionRecord::class),
            HealthPermission.getReadPermission(HeartRateRecord::class),
            HealthPermission.getReadPermission(RestingHeartRateRecord::class),
            HealthPermission.getReadPermission(HeartRateVariabilityRmssdRecord::class),
            HealthPermission.getReadPermission(StepsRecord::class),
            HealthPermission.getReadPermission(ActiveCaloriesBurnedRecord::class),
            HealthPermission.getReadPermission(ExerciseSessionRecord::class),
        )
        const val BACKGROUND_PERMISSION = HealthPermission.PERMISSION_READ_HEALTH_DATA_IN_BACKGROUND

        // Zepp, la app del reloj. Fit y Hevy también escriben pasos, pulso, sueño y entrenos, con otros
        // cálculos y duplicados: todo se lee solo del reloj
        const val WATCH_APP = "com.huami.watch.hmwatchmanager"
    }

    private class DayBuilder(val date: LocalDate) {
        var steps: Long? = null
        var activeKcal: Double? = null
        var heartRate: HeartRate? = null
        val restingHr = mutableListOf<RestingHr>()
        val hrv = mutableListOf<Hrv>()
        val sleep = mutableListOf<Sleep>()
        val exercise = mutableListOf<Exercise>()

        fun build() = Day(date, steps, activeKcal, heartRate, restingHr, hrv, sleep, exercise)
    }

    /** Días locales [first, last] con lo que permitan los permisos concedidos. */
    suspend fun read(first: LocalDate, last: LocalDate, granted: Set<String>): List<Day> {
        fun allowed(type: KClass<out Record>) = HealthPermission.getReadPermission(type) in granted

        val days = generateSequence(first) { it.plusDays(1) }.takeWhile { it <= last }
            .associateWith { DayBuilder(it) }
        val start = first.atStartOfDay(zone).toInstant()
        val end = last.plusDays(1).atStartOfDay(zone).toInstant()
        fun dayOf(moment: Instant) = days[moment.atZone(zone).toLocalDate()]

        // Agregados por día local, solo del reloj: con todas las apps, Health Connect suma los pasos del
        // móvil en los tramos en que el reloj no registra nada y el total supera al de las dos
        val metrics = buildSet {
            if (allowed(StepsRecord::class)) add(StepsRecord.COUNT_TOTAL)
            if (allowed(ActiveCaloriesBurnedRecord::class)) {
                add(ActiveCaloriesBurnedRecord.ACTIVE_CALORIES_TOTAL)
            }
            if (allowed(HeartRateRecord::class)) {
                addAll(listOf(HeartRateRecord.BPM_MIN, HeartRateRecord.BPM_AVG, HeartRateRecord.BPM_MAX))
            }
        }
        if (metrics.isNotEmpty()) {
            val groups = client.aggregateGroupByPeriod(
                AggregateGroupByPeriodRequest(
                    metrics = metrics,
                    timeRangeFilter = TimeRangeFilter.between(
                        first.atStartOfDay(),
                        last.plusDays(1).atStartOfDay(),
                    ),
                    timeRangeSlicer = Period.ofDays(1),
                    dataOriginFilter = setOf(DataOrigin(WATCH_APP)),
                ),
            )
            for (group in groups) {
                val day = days[group.startTime.toLocalDate()] ?: continue
                val result = group.result
                day.steps = result[StepsRecord.COUNT_TOTAL]
                day.activeKcal = result[ActiveCaloriesBurnedRecord.ACTIVE_CALORIES_TOTAL]?.inKilocalories
                val min = result[HeartRateRecord.BPM_MIN]
                val avg = result[HeartRateRecord.BPM_AVG]
                val max = result[HeartRateRecord.BPM_MAX]
                if (min != null && avg != null && max != null) {
                    day.heartRate = HeartRate(min, avg.toDouble(), max)
                }
            }
        }

        if (allowed(SleepSessionRecord::class)) {
            // Una noche cuenta en el día en que termina: se lee también desde la víspera
            for (session in readAll(SleepSessionRecord::class, start.minus(Duration.ofDays(1)), end)) {
                dayOf(session.endTime)?.sleep?.add(
                    Sleep(
                        session.startTime,
                        session.endTime,
                        session.stages.map { SleepStage(it.stage, it.startTime, it.endTime) },
                    ),
                )
            }
        }
        if (allowed(RestingHeartRateRecord::class)) {
            for (record in readAll(RestingHeartRateRecord::class, start, end)) {
                dayOf(record.time)?.restingHr?.add(RestingHr(record.time, record.beatsPerMinute))
            }
        }
        if (allowed(HeartRateVariabilityRmssdRecord::class)) {
            for (record in readAll(HeartRateVariabilityRmssdRecord::class, start, end)) {
                dayOf(record.time)?.hrv?.add(Hrv(record.time, record.heartRateVariabilityMillis))
            }
        }
        if (allowed(ExerciseSessionRecord::class)) {
            // Solo el tipo y el horario: el título y las notas nunca salen del móvil
            for (session in readAll(ExerciseSessionRecord::class, start, end)) {
                dayOf(session.startTime)?.exercise?.add(
                    Exercise(session.exerciseType, session.startTime, session.endTime),
                )
            }
        }
        return days.values.map { Contract.sanitize(it.build()) }
    }

    private suspend fun <T : Record> readAll(type: KClass<T>, start: Instant, end: Instant): List<T> {
        val records = mutableListOf<T>()
        var pageToken: String? = null
        do {
            val response = client.readRecords(
                ReadRecordsRequest(
                    type,
                    TimeRangeFilter.between(start, end),
                    dataOriginFilter = setOf(DataOrigin(WATCH_APP)),
                    pageToken = pageToken,
                ),
            )
            records += response.records
            pageToken = response.pageToken
        } while (pageToken != null)
        return records
    }
}
