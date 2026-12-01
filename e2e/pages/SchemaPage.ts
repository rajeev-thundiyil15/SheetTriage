import { expect, type Locator, type Page } from '@playwright/test';

/** Step 2: the agent reads the file, asks what it couldn't work out, suggests rules, then runs. */
export class SchemaPage {
  readonly fileName: Locator;
  readonly columns: Locator;
  readonly conversation: Locator;
  readonly useSuggestionsLink: Locator;
  readonly notes: Locator;
  readonly runButton: Locator;
  readonly ownKey: Locator;
  readonly apiKey: Locator;
  readonly rememberKey: Locator;
  readonly keyNote: Locator;
  readonly limitNote: Locator;

  constructor(readonly page: Page) {
    this.fileName = page.locator('#file-name');
    this.columns = page.locator('#columns-section');
    this.conversation = page.locator('#conversation');
    this.useSuggestionsLink = page.getByRole('button', { name: 'Use your suggestions for everything' });
    this.notes = page.getByLabel('Anything else I should know?');
    this.runButton = page.getByRole('button', { name: 'Run Agent' });
    this.ownKey = page.locator('#own-key');
    this.apiKey = page.getByLabel('Your Anthropic API key');
    this.rememberKey = page.getByLabel('Remember it in this browser');
    this.keyNote = page.locator('#key-note');
    this.limitNote = page.locator('#limit-note');
  }

  async expectLoaded() {
    await expect(this.page).toHaveURL(/\/schema\?upload=/);
    await expect(this.columns).toBeVisible();
  }

  /** The column card the agent showed for this column. */
  column(name: string): Locator {
    return this.columns.locator('.chip').filter({ has: this.page.locator('.chip-name', { hasText: name }) });
  }

  /** The question the agent is asking now, if its text includes these words. */
  question(words: string): Locator {
    return this.page.locator('.question').filter({ hasText: words });
  }

  /** One answer inside a question card. */
  answer(question: Locator, label: string): Locator {
    return question.locator('.question-option').filter({ hasText: label });
  }

  /** Moves past the question being asked, keeping the selected answer. */
  async nextQuestion() {
    await this.page.locator('.question').getByRole('button', { name: /^(Next|Done)$/ }).click();
  }

  /** The suggested rules the agent found and tested. */
  get suggestedRules(): Locator {
    return this.page.locator('#rules-list .rule-suggestion');
  }

  /** The suggested rule whose description includes these words. */
  suggestedRule(words: string): Locator {
    return this.suggestedRules.filter({ hasText: words });
  }

  /** Tells the agent something in plain words and waits for its reply. */
  async tellAgent(text: string) {
    await this.goTo(this.notes);
    await this.notes.fill(text);
    await this.page.getByRole('button', { name: 'Send' }).click();
    await expect(this.conversation.locator('.msg-agent').last()).not.toContainText('Updating the checks');
  }

  /** Skips to the last step with the agent's suggestions, unless that step is already showing. */
  async acceptSuggestions() {
    await this.goTo(this.runButton);
  }

  private async goTo(target: Locator) {
    await this.expectLoaded();
    await expect(this.useSuggestionsLink.or(target).first()).toBeVisible();
    if (!(await target.isVisible())) await this.useSuggestionsLink.click();
    await expect(target).toBeVisible();
  }

  /** Opens "Use your own Anthropic API key" and types the key in. */
  async useOwnKey(key: string, { remember = false } = {}) {
    await this.acceptSuggestions();
    await this.page.getByText('Use your own Anthropic API key').click();
    await this.apiKey.fill(key);
    if (remember) await this.rememberKey.check();
  }

  async runAgent() {
    await this.acceptSuggestions();
    await this.runButton.click();
  }
}
