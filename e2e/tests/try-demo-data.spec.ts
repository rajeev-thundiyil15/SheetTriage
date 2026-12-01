import { expect, test } from '../pages/fixtures';

test('a visitor with no file tries the demo data from start to finish', async ({ uploadPage, schemaPage, resultsPage }) => {
  await test.step('click Try demo data', async () => {
    await uploadPage.tryDemoData();
  });

  await test.step('the schema page has read the demo file', async () => {
    await schemaPage.expectLoaded();
    await expect(schemaPage.fileName).toHaveText('event_registrations.csv: 40 rows, 9 columns');
  });

  await test.step('the agent asks one question at a time, with its suggestion picked', async () => {
    const dateQuestion = schemaPage.question('How should dates like');
    const monthFirst = schemaPage.answer(dateQuestion, 'Month first');
    await expect(dateQuestion).toContainText('Most dates are month first');
    await expect(monthFirst.getByRole('radio')).toBeChecked();
    await expect(monthFirst).toContainText('Suggested');
    await expect(schemaPage.question('Should country only allow')).toHaveCount(0);
  });

  await test.step('the answered question shrinks, and the next one appears', async () => {
    await schemaPage.nextQuestion();
    await expect(schemaPage.question('How should dates like')).toHaveCount(0);
    await expect(schemaPage.conversation).toContainText('Month first');
    const ticketQuestion = schemaPage.question('Should ticket_type only allow');
    await expect(ticketQuestion).toContainText('Question 2 of 5');
    await expect(ticketQuestion).toContainText("Left out because they're rare: 'Early Bird' (1)");
    await expect(schemaPage.column('ticket_type')).toContainText('Has a question');
    await expect(schemaPage.column('registered_on')).not.toContainText('Has a question');
  });

  await test.step('the run finishes with nothing to answer first', async () => {
    await schemaPage.runAgent();
    await resultsPage.expectFinished();
    await expect(resultsPage.headline).toContainText('of 40 rows are clean.');
  });
});
