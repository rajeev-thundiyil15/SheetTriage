import { expect, test } from '../pages/fixtures';

// The scripted server stands in for Claude's proposals for bookings.csv: four rules, of which
// the real code should offer only two. One is broken by most rows (a wrong guess) and one by
// none (nothing to flag). The file has one check-out before its check-in and one 300-night stay.
test('the agent suggests rules nobody wrote, and the ticked ones are flagged', async ({ uploadPage, schemaPage, resultsPage }) => {
  await test.step('upload a bookings file', async () => {
    await uploadPage.upload('bookings.csv');
    await schemaPage.expectLoaded();
  });

  await test.step('the agent shows what it tried, with the real test results', async () => {
    await expect(schemaPage.suggestedRules).toHaveCount(2);
    const log = schemaPage.page.locator('.agent-log-box');
    await log.locator('summary').click();
    await expect(log).toContainText('Tested “Check-in is after check-out”: 9 rows of 10 break it');
    await expect(log).toContainText("probably wrong about this data");
  });

  await test.step('only the rules that most rows follow but some break are offered', async () => {
    await expect(schemaPage.suggestedRules).toHaveCount(2);
    const dates = schemaPage.suggestedRule('Check-out is after check-in');
    await expect(dates).toContainText('1 row breaks it, out of 10 checked.');
    await expect(dates).toContainText('Row 4: check_out 2024-03-02 is not after check_in 2024-03-04');
    await expect(schemaPage.suggestedRule('Nights between 1 and 30')).toContainText('Row 8: nights 300 is above 30');
    await expect(schemaPage.suggestedRule('Check-in is after check-out')).toHaveCount(0);
    await expect(schemaPage.suggestedRule('Booking IDs')).toHaveCount(0);
  });

  await test.step('both are ticked, so the run flags both rows', async () => {
    await schemaPage.runAgent();
    await resultsPage.expectFinished();
    await expect(resultsPage.headline).toHaveText('8 of 10 rows are clean.');
    await expect(resultsPage.flaggedCells).toHaveText(['2024-03-02', '300']);
  });

  await test.step('the run checks its own work at the end', async () => {
    await expect(resultsPage.log).toContainText('every problem left in the file is in the error report');
  });
});

test('unticked suggestions are left out of the run', async ({ uploadPage, schemaPage, resultsPage }) => {
  await uploadPage.upload('bookings.csv');
  await schemaPage.expectLoaded();
  await expect(schemaPage.suggestedRules).toHaveCount(2);

  for (const rule of await schemaPage.suggestedRules.all()) {
    await rule.getByRole('checkbox').uncheck();
  }
  await schemaPage.runAgent();
  await resultsPage.expectFinished();
  await expect(resultsPage.headline).toHaveText('All 10 rows are clean.');
});
