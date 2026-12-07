#import <AppKit/AppKit.h>
#import <IOKit/hidsystem/IOHIDEventSystemClient.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>

static const char *programName = "wn-keymap";
static const int usageExitCode = 64;
static NSString *const utmBundleIdentifier = @"com.utmapp.UTM";
static NSString *const mappingSourceKey = @"HIDKeyboardModifierMappingSrc";
static NSString *const mappingDestinationKey = @"HIDKeyboardModifierMappingDst";
static CFStringRef const userKeyMappingKey = CFSTR("UserKeyMapping");

static IOHIDEventSystemClientRef client;
static NSArray<NSArray<NSNumber *> *> *mappings;
static NSString *statePath;
static BOOL active = NO;

static void usageError(NSString *message) {
	fprintf(stderr, "%s: %s\n", programName, message.UTF8String);
	fprintf(stderr, "usage: %s --state FILE [--map SRC:DST ...]\n", programName);
	exit(usageExitCode);
}

static NSNumber *parseUsage(NSString *text) {
	NSString *lowered = text.lowercaseString;
	if (![lowered hasPrefix:@"0x"] || lowered.length == 2) {
		return nil;
	}
	NSScanner *scanner = [NSScanner scannerWithString:lowered];
	unsigned long long value = 0;
	if (![scanner scanHexLongLong:&value] || !scanner.atEnd) {
		return nil;
	}
	return @(value);
}

static NSArray<NSNumber *> *parsePair(NSString *text) {
	NSArray<NSString *> *parts = [text componentsSeparatedByString:@":"];
	if (parts.count != 2) {
		return nil;
	}
	NSNumber *source = parseUsage(parts[0]);
	NSNumber *destination = parseUsage(parts[1]);
	if (source == nil || destination == nil) {
		return nil;
	}
	return @[source, destination];
}

static NSString *pairText(NSArray<NSNumber *> *pair) {
	return [NSString stringWithFormat:@"%#llx:%#llx", pair[0].unsignedLongLongValue, pair[1].unsignedLongLongValue];
}

static void parseArguments(int argc, const char *argv[]) {
	NSMutableArray *parsed = [NSMutableArray array];
	for (int index = 1; index < argc; index += 2) {
		NSString *option = @(argv[index]);
		if (index + 1 >= argc) {
			usageError([NSString stringWithFormat:@"%@ needs a value", option]);
		}
		NSString *value = @(argv[index + 1]);
		if ([option isEqualToString:@"--state"]) {
			statePath = value;
		} else if ([option isEqualToString:@"--map"]) {
			NSArray *pair = parsePair(value);
			if (pair == nil) {
				usageError([NSString stringWithFormat:@"bad mapping %@, expected hex SRC:DST such as 0x700000039:0x700000062", value]);
			}
			[parsed addObject:pair];
		} else {
			usageError([NSString stringWithFormat:@"unknown argument %@", option]);
		}
	}
	if (statePath == nil) {
		usageError(@"--state is required");
	}
	mappings = parsed;
}

static NSArray<NSNumber *> *entryPair(NSDictionary *entry) {
	id source = entry[mappingSourceKey];
	id destination = entry[mappingDestinationKey];
	if (![source isKindOfClass:[NSNumber class]] || ![destination isKindOfClass:[NSNumber class]]) {
		return nil;
	}
	return @[@([source unsignedLongLongValue]), @([destination unsignedLongLongValue])];
}

static NSArray<NSDictionary *> *readEntries(void) {
	id value = CFBridgingRelease(IOHIDEventSystemClientCopyProperty(client, userKeyMappingKey));
	return [value isKindOfClass:[NSArray class]] ? value : @[];
}

static void writeEntries(NSArray<NSDictionary *> *entries) {
	if (!IOHIDEventSystemClientSetProperty(client, userKeyMappingKey, (__bridge CFArrayRef)entries)) {
		fprintf(stderr, "%s: cannot write UserKeyMapping\n", programName);
	}
}

static NSArray<NSArray<NSNumber *> *> *readRecordedPairs(void) {
	NSString *text = [NSString stringWithContentsOfFile:statePath encoding:NSUTF8StringEncoding error:nil];
	NSMutableArray *pairs = [NSMutableArray array];
	for (NSString *line in [text componentsSeparatedByString:@"\n"]) {
		NSArray *pair = parsePair(line);
		if (pair != nil) {
			[pairs addObject:pair];
		}
	}
	return pairs;
}

static BOOL recordPairs(NSArray<NSArray<NSNumber *> *> *pairs) {
	NSMutableString *text = [NSMutableString string];
	for (NSArray *pair in pairs) {
		[text appendFormat:@"%@\n", pairText(pair)];
	}
	NSError *error = nil;
	if (![text writeToFile:statePath atomically:YES encoding:NSUTF8StringEncoding error:&error]) {
		fprintf(stderr, "%s: cannot write %s: %s\n", programName, statePath.UTF8String, error.localizedDescription.UTF8String);
		return NO;
	}
	return YES;
}

static void removeRecordedEntries(void) {
	NSArray *recorded = readRecordedPairs();
	if (recorded.count > 0) {
		NSArray *entries = readEntries();
		NSMutableArray *kept = [NSMutableArray array];
		NSMutableArray *remaining = [recorded mutableCopy];
		for (NSDictionary *entry in entries) {
			NSArray *pair = entryPair(entry);
			NSUInteger index = pair == nil ? NSNotFound : [remaining indexOfObject:pair];
			if (index == NSNotFound) {
				[kept addObject:entry];
			} else {
				[remaining removeObjectAtIndex:index];
			}
		}
		if (kept.count != entries.count) {
			writeEntries(kept);
		}
	}
	[[NSFileManager defaultManager] removeItemAtPath:statePath error:nil];
}

static void activate(void) {
	if (active) {
		return;
	}
	active = YES;
	NSArray *entries = readEntries();
	NSMutableSet *sources = [NSMutableSet set];
	for (NSDictionary *entry in entries) {
		NSArray *pair = entryPair(entry);
		if (pair != nil) {
			[sources addObject:pair[0]];
		}
	}
	NSMutableArray *added = [NSMutableArray array];
	NSMutableArray *updated = [entries mutableCopy];
	for (NSArray<NSNumber *> *mapping in mappings) {
		if ([sources containsObject:mapping[0]]) {
			continue;
		}
		[added addObject:mapping];
		[updated addObject:@{mappingSourceKey: mapping[0], mappingDestinationKey: mapping[1]}];
	}
	if (added.count > 0 && recordPairs(added)) {
		writeEntries(updated);
	}
	printf("%s: map on\n", programName);
}

static void deactivate(void) {
	removeRecordedEntries();
	if (!active) {
		return;
	}
	active = NO;
	printf("%s: map off\n", programName);
}

static void update(NSRunningApplication *application) {
	if ([application.bundleIdentifier isEqualToString:utmBundleIdentifier]) {
		activate();
	} else {
		deactivate();
	}
}

int main(int argc, const char *argv[]) {
	@autoreleasepool {
		setvbuf(stdout, NULL, _IOLBF, 0);
		signal(SIGPIPE, SIG_IGN);
		parseArguments(argc, argv);
		client = IOHIDEventSystemClientCreateSimpleClient(kCFAllocatorDefault);
		removeRecordedEntries();
		if (mappings.count == 0) {
			return 0;
		}
		NSMutableArray *signalSources = [NSMutableArray array];
		for (NSNumber *signalNumber in @[@(SIGINT), @(SIGTERM)]) {
			signal(signalNumber.intValue, SIG_IGN);
			dispatch_source_t source = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, signalNumber.unsignedLongValue, 0, dispatch_get_main_queue());
			dispatch_source_set_event_handler(source, ^{
				deactivate();
				exit(0);
			});
			dispatch_resume(source);
			[signalSources addObject:source];
		}
		update(NSWorkspace.sharedWorkspace.frontmostApplication);
		[NSWorkspace.sharedWorkspace.notificationCenter addObserverForName:NSWorkspaceDidActivateApplicationNotification object:nil queue:NSOperationQueue.mainQueue usingBlock:^(NSNotification *notification) {
			update(notification.userInfo[NSWorkspaceApplicationKey]);
		}];
		[[NSRunLoop mainRunLoop] run];
	}
	return 0;
}
