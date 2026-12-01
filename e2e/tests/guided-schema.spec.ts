import { expect, test } from '../pages/fixtures';

// The schema page as a conversation: the agent reads the file, asks only what it couldn't work out,
// takes rules in plain words, and keeps every earlier answer when someone goes back to change one.
test('a person tells the agent a rule in plain words, and it says what it changed', async ({ uploadPage, schemaPage, resultsPage }) => {
  await uploadPage.upload('orders.csv');
  await schemaPage.expectLoaded();

  await test.step('nothing needed asking, so the agent goes straight to "anything else?"', async () => {
    await expect(schemaPage.conversation).toContainText('Nothing about the columns needed asking.');
    await expect(schemaPage.notes).toBeVisible();
    await expect(schemaPage.runButton).toBeHidden();
  });

  await test.step('the reply lists the change, and the column card shows it', async () => {
    await schemaPage.tellAgent("quantity can't be over 1");
    await expect(schemaPage.conversation).toContainText('quantity: Maximum of 1');
    await expect(schemaPage.column('quantity')).toContainText('at most 1');
  });

  await test.step('the run flags what breaks the new rule', async () => {
    await schemaPage.page.getByRole('button', { name: "That's everything" }).click();
    await schemaPage.runAgent();
    await resultsPage.expectFinished();
    await expect(resultsPage.flaggedCells.filter({ hasText: /^[2-9]$/ }).first()).toBeVisible();
  });
});

test('going back to change an answer keeps the later steps', async ({ uploadPage, schemaPage }) => {
  await uploadPage.tryDemoData();
  await schemaPage.acceptSuggestions();
  await expect(schemaPage.conversation).toContainText('registered_on: Month first');

  await schemaPage.conversation.locator('.summary', { hasText: 'registered_on' }).getByRole('button', { name: 'Change' }).click();
  const dateQuestion = schemaPage.question('How should dates like');
  await schemaPage.answer(dateQuestion, 'Day first').click();
  await expect(schemaPage.column('registered_on')).toContainText('Date, day first');
  await schemaPage.nextQuestion();

  await expect(schemaPage.conversation).toContainText('registered_on: Day first');
  await expect(schemaPage.runButton).toBeVisible();
});

test('clicking a column card opens its checks to edit', async ({ uploadPage, schemaPage }) => {
  await uploadPage.upload('orders.csv');
  await schemaPage.column('quantity').click();
  const card = schemaPage.page.locator('.column-card[data-column="quantity"]');
  await expect(card).toBeVisible();
  await card.getByLabel('Maximum').fill('5');
  await card.getByLabel('Maximum').blur();
  await expect(schemaPage.column('quantity')).toContainText('at most 5');
});
