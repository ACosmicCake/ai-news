package io.github.acosmiccake.ainews;

import android.app.job.JobParameters;
import android.app.job.JobService;

/** Android runs this on the schedule set in Alerts.schedule, when the phone has a connection. */
public class CheckService extends JobService {
    private Thread worker;

    @Override
    public boolean onStartJob(JobParameters params) {
        worker = new Thread(() -> {
            Alerts.check(getApplicationContext(), false);
            jobFinished(params, false);
        }, "feed-check");
        worker.start();
        return true;
    }

    @Override
    public boolean onStopJob(JobParameters params) {
        if (worker != null) worker.interrupt();
        return true;
    }
}
