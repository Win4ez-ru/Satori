import XCTest

/// Account-free native flows; no system Calendar, microphone or notification grants.
@MainActor final class SatoriUITests: XCTestCase {
    override func setUpWithError() throws { continueAfterFailure = false }

    private func preview(_ state: String = "free", theme: String = "dark") -> XCUIApplication {
        let app = XCUIApplication()
        app.launchArguments = ["--meeting-replay", "-demoMeetingState", state, "-satoriAppearance", theme, "-AppleLanguages", "(ru)", "-AppleLocale", "ru_RU"]
        app.launch()
        return app
    }

    private func keep(_ title: String, _ app: XCUIApplication) {
        let attachment = XCTAttachment(screenshot: app.screenshot())
        attachment.name = title
        attachment.lifetime = .keepAlways
        add(attachment)
    }

    func testFreeMeeting() {
        let app = preview()
        XCTAssertTrue(app.staticTexts["Telegram · Андрей"].waitForExistence(timeout: 15))
        keep("Friday-free", app)
        let add = app.buttons["addMeeting"]
        XCTAssertTrue(add.exists && add.isEnabled)
        add.tap()
        XCTAssertTrue(app.staticTexts["Добавлено"].waitForExistence(timeout: 5))
        keep("Meeting-saved", app)
        XCTAssertFalse(add.exists)
    }

    func testConflictingMeeting() {
        let app = preview("conflict")
        XCTAssertTrue(app.staticTexts["19:45–20:30 · Созвон с командой"].waitForExistence(timeout: 15))
        keep("Friday-conflict", app)
        XCTAssertFalse(app.buttons["addMeeting"].exists)
    }

    func testDurationAndUnavailable() {
        for (state, title) in [("duration", "Сколько продлится встреча?"), ("unavailable", "Занятость проверить не удалось.")] {
            let app = preview(state, theme: "light")
            XCTAssertTrue(app.staticTexts[title].waitForExistence(timeout: 15))
            keep("Meeting-" + state, app)
            XCTAssertFalse(app.buttons["addMeeting"].exists)
            app.terminate()
        }
    }

    func testMeetingComposerAboveKeyboard() {
        let app = preview()
        let source = app.staticTexts["Telegram · Андрей"]
        XCTAssertTrue(source.waitForExistence(timeout: 15))
        let field = app.textFields["chatComposer"]
        field.tap()
        XCTAssertTrue(app.keyboards.firstMatch.waitForExistence(timeout: 5))
        keep("Chat-keyboard", app)
        XCTAssertTrue(source.isHittable)
        XCTAssertLessThanOrEqual(field.frame.maxY, app.keyboards.firstMatch.frame.minY)
    }

    func testHistoryTodayAndSettings() {
        let app = preview(theme: "light")
        XCTAssertTrue(app.staticTexts["Telegram · Андрей"].waitForExistence(timeout: 15))
        app.buttons["История разговоров"].tap()
        XCTAssertTrue(app.buttons["Новый разговор"].waitForExistence(timeout: 5))
        keep("History", app)
        app.buttons["Готово"].firstMatch.tap()
        app.tabBars.buttons["Сегодня"].tap()
        XCTAssertTrue(app.staticTexts["Проверить макет корпуса"].waitForExistence(timeout: 5))
        keep("Today", app)
        app.buttons["openScheduleImport"].tap()
        XCTAssertTrue(app.textFields["year"].waitForExistence(timeout: 5))
        keep("Schedule", app)
        app.buttons["Готово"].firstMatch.tap()
        app.tabBars.buttons["Настройки"].tap()
        XCTAssertTrue(app.buttons["Проверить соединение"].waitForExistence(timeout: 5))
        keep("Settings", app)
    }

    func testDailyChatDraftSurvivesNavigationAndConnectionIsInSettings() throws {
        let app = XCUIApplication()
        app.launchArguments = ["--mobile-synthetic"]
        app.launch()
        let composer = app.descendants(matching: .any).matching(identifier: "chatComposer").firstMatch
        XCTAssertTrue(composer.waitForExistence(timeout: 15))
        XCTAssertFalse(app.buttons["sendMessage"].isEnabled)
        keep("First-launch", app)
        composer.tap(); composer.typeText("Synthetic offline draft")
        app.buttons["Готово"].firstMatch.tap()
        app.tabBars.buttons["Настройки"].tap()
        XCTAssertTrue(app.textFields["macURL"].waitForExistence(timeout: 5))
        XCTAssertTrue(app.descendants(matching: .any).matching(identifier: "macFingerprint").firstMatch.exists)
        XCTAssertTrue(app.secureTextFields["macPairingCode"].exists)
        XCTAssertFalse(app.buttons["pairMac"].isEnabled)
        keep("Pairing", app)
        app.tabBars.buttons["Разговор"].tap()
        let restoredComposer = app.descendants(matching: .any).matching(identifier: "chatComposer").firstMatch
        XCTAssertTrue(restoredComposer.waitForExistence(timeout: 5))
        XCTAssertEqual(restoredComposer.value as? String, "Synthetic offline draft")
        XCTAssertFalse(app.buttons["sendMessage"].isEnabled)
    }

    func testTodayRetainsReviewedScheduleWorkflowWithoutCalendarAccess() throws {
        let app = XCUIApplication()
        app.launchArguments = ["--mobile-synthetic"]
        app.launch()
        XCTAssertTrue(app.tabBars.buttons["Сегодня"].waitForExistence(timeout: 15))
        app.tabBars.buttons["Сегодня"].tap()
        let open = app.buttons["openScheduleImport"]
        XCTAssertTrue(open.waitForExistence(timeout: 5)); open.tap()
        XCTAssertTrue(app.textFields["year"].waitForExistence(timeout: 5))
        XCTAssertFalse(app.buttons["confirmImport"].exists)
        app.buttons["Готово"].firstMatch.tap()
        XCTAssertTrue(app.buttons["openScheduleImport"].waitForExistence(timeout: 5))
    }

    func testSyntheticPhotoRequiresExplicitHumanWeekReview() throws {
        let app = XCUIApplication()
        app.launchArguments = ["--schedule-ui-test", "--synthetic-weekly-photo-smoke"]
        app.launch()
        let source = app.staticTexts["sourceStatus"]
        XCTAssertTrue(source.waitForExistence(timeout: 10))
        expectation(for: NSPredicate(format: "label CONTAINS %@", "Проверь ориентацию"), evaluatedWith: source)
        waitForExpectations(timeout: 90)
        let start = app.textFields["photoWeekStart"]
        reveal(start, in: app)
        XCTAssertTrue(start.exists)
        XCTAssertEqual(start.value as? String, "Первый день на фото: YYYY-MM-DD")
        XCTAssertFalse(app.staticTexts["scheduleValid"].exists)
        XCTAssertFalse(app.buttons["confirmImport"].exists)
        XCTAssertFalse(app.buttons["confirmPhotoReview"].exists)
        keep("Photo-review", app)
    }

    func testManualTextReviewWithoutCalendarAccess() throws {
        let app = XCUIApplication()
        app.launchArguments = ["--schedule-ui-test"]
        app.launch()
        let source = app.textViews["sourceText"]
        reveal(source, in: app)
        source.tap()
        source.typeText("02 09:00-18:00\n04 10:00-19:00")
        app.buttons["Закончить ввод"].tap()
        let parse = app.buttons["parseRows"]
        reveal(parse, in: app)
        parse.tap()
        let valid = app.staticTexts["scheduleValid"]
        reveal(valid, in: app)
        XCTAssertTrue(valid.exists)
        XCTAssertTrue(app.staticTexts["2026-11-02"].exists)
        XCTAssertTrue(app.staticTexts["2026-11-04"].exists)
        keep("Shift-review", app)
        let status = app.staticTexts["calendarStatus"]
        reveal(status, in: app)
        XCTAssertTrue(status.waitForExistence(timeout: 5))
        XCTAssertEqual(status.label, "Календарь не подключён.")
        XCTAssertFalse(app.buttons["confirmImport"].exists)
    }

    func testStartupUsesExplicitUserMonthWithoutCalendarGrant() throws {
        let app = XCUIApplication()
        app.launchArguments = ["--schedule-ui-test"]
        app.launch()
        XCTAssertTrue(app.textFields["year"].waitForExistence(timeout: 10))
        XCTAssertEqual(app.textFields["year"].value as? String, "2026")
        XCTAssertEqual(app.textFields["month"].value as? String, "11")
        XCTAssertEqual(app.textFields["timeZone"].value as? String, "Europe/Moscow")
        let status = app.staticTexts["calendarStatus"]
        reveal(status, in: app)
        XCTAssertTrue(status.waitForExistence(timeout: 5))
        XCTAssertEqual(status.label, "Календарь не подключён.")
        XCTAssertFalse(app.buttons["confirmImport"].exists)
    }

    private func reveal(_ element: XCUIElement, in app: XCUIApplication) {
        for _ in 0..<18 {
            if element.exists && element.isHittable { return }
            app.swipeUp()
        }
    }
}
